"""账本安全存储层：目录隔离护栏、文件锁并发防护、原子落盘与原子备份、隐私权限收敛。"""

import contextlib
import fcntl
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

SCHEMA_VERSION = 1
LEDGER_FILENAME = "trades.json"
BACKUP_FILENAME = "trades.json.bak"
LOCK_FILENAME = ".trades.lock"

# 技能根目录：严禁将用户真实交易数据写入产品目录内部
SKILL_ROOT = Path(__file__).resolve().parent.parent.parent

_TRADE_ID_SEQ_RE = re.compile(r"^TJ-\d{8}-(\d+)$")
_REQUIRED_TRADE_KEYS = (
    "id",
    "status",
    "ticker",
    "asset",
    "direction",
    "currency",
    "multiplier",
    "opened_date",
    "initial_plan",
    "events",
    "position",
)


class StoreError(RuntimeError):
    """账本存储读取、校验或写入异常（退出码 2）。"""


def assert_outside_skill_root(path: Path, label: str = "路径") -> Path:
    resolved = path.expanduser().resolve()
    skill_resolved = SKILL_ROOT.resolve()
    if resolved == skill_resolved or skill_resolved in resolved.parents:
        raise ValueError(
            "安全拒绝：{}不能位于技能产品目录内部（{}），请指向独立外部目录".format(label, resolved)
        )
    return resolved


def resolve_home_dir(override_home: Optional[str] = None) -> Path:
    """解析账本数据目录：显式 --home（不允许空/纯空格）> TRADE_JOURNAL_HOME > 默认 ~/.trade-journal。"""
    if override_home is not None:
        cleaned = override_home.strip()
        if not cleaned:
            raise ValueError("--home 不能为空字符串或纯空格（防止误写入默认主账本）")
        target = Path(cleaned)
    else:
        env_raw = os.environ.get("TRADE_JOURNAL_HOME", "").strip()
        target = Path(env_raw) if env_raw else (Path.home() / ".trade-journal")
    return assert_outside_skill_root(target, label="账本数据目录")


def empty_ledger() -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "next_seq": 1,
        "trades": [],
    }


def _extract_max_seq(trades: list) -> int:
    max_seq = 0
    for item in trades:
        tid = str(item.get("id") or "")
        m = _TRADE_ID_SEQ_RE.match(tid)
        if m:
            val = int(m.group(1))
            if val > max_seq:
                max_seq = val
    return max_seq


def _validate_ledger_schema(data: Any, path: Path) -> Dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("trades"), list):
        raise StoreError("账本顶层结构异常（{}），缺少 trades 列表".format(path))
    seen_ids = set()
    for idx, t in enumerate(data["trades"]):
        if not isinstance(t, dict):
            raise StoreError("账本第 {} 条记录不是合法对象（{}）".format(idx + 1, path))
        missing = [k for k in _REQUIRED_TRADE_KEYS if k not in t]
        if missing:
            raise StoreError(
                "账本第 {} 条记录缺少关键字段 {}（{}）".format(idx + 1, ",".join(missing), path)
            )
        if not isinstance(t["initial_plan"], dict) or not isinstance(t["events"], list) or not isinstance(t["position"], dict):
            raise StoreError("账本记录 {} 内部结构损坏（{}）".format(t.get("id"), path))
        tid_u = str(t["id"]).upper()
        if tid_u in seen_ids:
            raise StoreError("账本存在重复交易编号 {}（{}）".format(t["id"], path))
        seen_ids.add(tid_u)

    max_existing = _extract_max_seq(data["trades"])
    raw_seq = data.get("next_seq")
    valid_seq = raw_seq if (type(raw_seq) is int and raw_seq >= 1) else 1
    data["next_seq"] = max(valid_seq, max_existing + 1, 1)
    data.setdefault("schema_version", SCHEMA_VERSION)
    return data


def _atomic_write_text(
    target: Path, content: str, mode: int = 0o600, chmod_parent: bool = False
) -> None:
    tmp_path: Optional[Path] = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if chmod_parent:
            try:
                os.chmod(target.parent, 0o700)
            except OSError:
                pass
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-" + target.name + "-", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception as exc:
        if tmp_path is not None:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
        raise StoreError("原子写入失败（{}）: {}".format(target, exc)) from exc


@contextlib.contextmanager
def ledger_lock(home_dir: Path) -> Iterator[None]:
    """跨进程互斥锁，避免并发命令覆盖彼此写入。"""
    try:
        home_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(home_dir, 0o700)
        except OSError:
            pass
        lock_path = home_dir / LOCK_FILENAME
        fh = open(lock_path, "a+", encoding="utf-8")
    except Exception as exc:
        raise StoreError("无法创建账本目录或锁文件（{}）: {}".format(home_dir, exc)) from exc
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def load_ledger(home_dir: Path) -> Dict[str, Any]:
    """读取并校验账本文件；不存在时返回空账本，若损坏绝不静默清空。"""
    path = home_dir / LEDGER_FILENAME
    if not path.exists():
        return empty_ledger()
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception as exc:
        raise StoreError(
            "账本文件损坏或无法解析（{}），已停止写入以防数据丢失；可检查同目录 {} 备份恢复".format(
                path, BACKUP_FILENAME
            )
        ) from exc
    return _validate_ledger_schema(data, path)


def save_ledger(home_dir: Path, ledger: Dict[str, Any]) -> Path:
    """原子落盘并原子更新上一份有效备份（.bak），严格禁止 NaN/Inf。"""
    target = home_dir / LEDGER_FILENAME
    backup = home_dir / BACKUP_FILENAME
    try:
        serialized = json.dumps(ledger, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    except ValueError as exc:
        raise StoreError("账本包含非法非有限数值，拒绝落盘: {}".format(exc)) from exc

    if target.exists():
        try:
            old_text = target.read_text(encoding="utf-8")
            _atomic_write_text(backup, old_text, mode=0o600, chmod_parent=True)
        except StoreError:
            raise
        except Exception as exc:
            raise StoreError("创建原子备份失败: {}".format(exc)) from exc

    _atomic_write_text(target, serialized, mode=0o600, chmod_parent=True)
    return target


def export_ledger_atomic(
    home_dir: Path, ledger: Dict[str, Any], output_raw: str, force: bool = False
) -> Path:
    """安全导出账本到外部文件（禁止写进产品目录、禁止覆盖活跃账本、默认不静默覆写）。"""
    cleaned = (output_raw or "").strip()
    if not cleaned:
        raise ValueError("--output 导出路径不能为空")
    out_path = assert_outside_skill_root(Path(cleaned), label="导出路径")
    if out_path.exists() and out_path.is_dir():
        raise ValueError("导出路径不能是已存在的目录: {}".format(out_path))
    active_files = {
        (home_dir / LEDGER_FILENAME).resolve(),
        (home_dir / BACKUP_FILENAME).resolve(),
        (home_dir / LOCK_FILENAME).resolve(),
    }
    if out_path in active_files:
        raise ValueError("安全拒绝：导出路径不能覆盖当前活跃账本或备份文件（{}）".format(out_path))
    if out_path.exists() and not force:
        raise ValueError("目标文件已存在（{}），如需覆盖请显式加 --force".format(out_path))

    try:
        serialized = json.dumps(ledger, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    except ValueError as exc:
        raise StoreError("账本序列化异常: {}".format(exc)) from exc
    _atomic_write_text(out_path, serialized, mode=0o600)
    return out_path
