# -*- coding: utf-8 -*-
"""通用基础工具：退出码、状态目录隔离、并发锁、输入校验与全量脱敏。"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, Optional

EXIT_OK = 0
EXIT_RUNTIME = 2
EXIT_USAGE = 3

SKILL_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HOME_DIR = Path.home() / ".deep-analyst"
DEFAULT_MODEL = "gemini-4-neon-high"
DEFAULT_TIMEOUT_SECONDS = 90
MIN_TIMEOUT_SECONDS = 15
MAX_TIMEOUT_SECONDS = 300
MAX_CONTEXT_CHARS = 12000
MAX_QUESTION_CHARS = 4000

VALID_MODES = ("debunk", "devils-advocate", "earnings", "general")
VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODEL_EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh|max)$", re.IGNORECASE)
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,11}$")
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")

DISCLAIMER_ZH = "本输出仅提供公开新闻线索与 AI 深度推演参考，不构成任何买卖建议；最终决策与仓位控制由用户自行承担。"

# 常见密钥与凭据兜底脱敏模式
_SECRET_PATTERNS = (
    (re.compile(r"tvly-[A-Za-z0-9_\-]{6,}"), "tvly-***REDACTED***"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE), r"\1***REDACTED***"),
    (re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_\-]{12,}"), "sk-***REDACTED***"),
    (re.compile(r"\bsbp_[A-Za-z0-9]{12,}"), "sbp_***REDACTED***"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{12,}"), "gh_***REDACTED***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}"), "github_pat_***REDACTED***"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{16,}"), "AIza***REDACTED***"),
    (re.compile(r"(://)([^/\s:@]{1,64}):([^/\s@]{1,128})@"), r"\1***:***@"),
)


class DeepAnalystError(Exception):
    """工具基础异常，携带规范退出码。"""

    def __init__(self, message: str, exit_code: int = EXIT_RUNTIME, code: str = "RUNTIME_ERROR") -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.code = code


class UsageError(DeepAnalystError):
    """参数、输入或配置不合法（退出码 3）。"""

    def __init__(self, message: str, code: str = "USAGE_ERROR") -> None:
        super().__init__(message, exit_code=EXIT_USAGE, code=code)


class RuntimeToolError(DeepAnalystError):
    """外部搜索、AGY 执行或读写失败（退出码 2）。"""

    def __init__(self, message: str, code: str = "RUNTIME_ERROR") -> None:
        super().__init__(message, exit_code=EXIT_RUNTIME, code=code)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def format_iso_utc(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_date_cst(ts: dt.datetime) -> str:
    cst = dt.timezone(dt.timedelta(hours=8))
    return ts.astimezone(cst).strftime("%Y-%m-%d")


def now_iso_utc() -> str:
    return format_iso_utc(now_utc())


def today_cst_str() -> str:
    return format_date_cst(now_utc())


def parse_iso_utc(raw: Any) -> Optional[dt.datetime]:
    """严格解析 ISO-8601 时间戳为带时区的 UTC datetime；非法输入返回 None。"""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(dt.timezone.utc)


def safe_float(val: Any) -> Optional[float]:
    """安全转为有限浮点数（显式排除 bool、NaN 与 Inf）。"""
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def safe_int(val: Any, default: Optional[int] = None) -> Optional[int]:
    """安全转为整数（显式排除 bool）。"""
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def is_within(path: Path, parent: Path) -> bool:
    """判断 path 是否等于或位于 parent 目录内部（基于解析后的绝对真实路径，防 symlink 逃逸）。"""
    resolved_path = path.resolve()
    resolved_parent = parent.resolve()
    try:
        resolved_path.relative_to(resolved_parent)
        return True
    except ValueError:
        return False


def _forbidden_root_homes() -> set[Path]:
    """禁止直接拿根目录、家目录或系统临时根目录作为状态目录，防止 chmod 误伤共享目录权限。"""
    roots = {
        Path("/").resolve(),
        Path.home().resolve(),
        Path("/tmp").resolve(),
        Path("/var/tmp").resolve(),
        Path(tempfile.gettempdir()).resolve(),
    }
    env_tmp = os.environ.get("TMPDIR")
    if env_tmp and env_tmp.strip():
        with contextlib.suppress(OSError):
            roots.add(Path(env_tmp.strip()).resolve())
    return roots


def resolve_home(home_arg: Optional[str] = None) -> Path:
    """解析状态目录，严禁落入技能目录内部或系统/家目录根路径。"""
    if home_arg is not None:
        raw = home_arg.strip()
        if not raw:
            raise UsageError("--home 不能为空字符串", code="INVALID_HOME")
        if raw.startswith("-"):
            raise UsageError("--home 路径不能以 '-' 开头：{}".format(raw), code="INVALID_HOME")
        candidate = Path(raw).expanduser()
    else:
        env_raw = os.environ.get("DEEP_ANALYST_HOME")
        if env_raw is not None:
            raw = env_raw.strip()
            if not raw:
                raise UsageError("环境变量 DEEP_ANALYST_HOME 不能为空字符串", code="INVALID_HOME")
            if raw.startswith("-"):
                raise UsageError("环境变量 DEEP_ANALYST_HOME 不能以 '-' 开头", code="INVALID_HOME")
            candidate = Path(raw).expanduser()
        else:
            candidate = DEFAULT_HOME_DIR

    resolved = candidate.resolve()
    if is_within(resolved, SKILL_ROOT):
        raise UsageError(
            "安全拒绝：状态目录不得位于技能目录内部（{}），请改用外部目录或 DEEP_ANALYST_HOME".format(SKILL_ROOT),
            code="HOME_INSIDE_SKILL",
        )
    if resolved in _forbidden_root_homes():
        raise UsageError(
            "安全拒绝：状态目录不能直接使用系统根目录、家目录或临时根目录（{}），请使用专属子目录".format(resolved),
            code="FORBIDDEN_HOME_ROOT",
        )
    return resolved


def ensure_private_dir(path: Path) -> Path:
    """确保专属状态目录存在，并仅对目标目录自身收敛为 0o700 权限（不改动已有父目录权限）。"""
    try:
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
            os.chmod(path, 0o700)
        elif not path.is_dir():
            raise RuntimeToolError("状态路径不是目录：{}".format(path), code="INVALID_HOME_TYPE")
        else:
            os.chmod(path, 0o700)
    except OSError as exc:
        raise RuntimeToolError("无法创建或配置状态目录 {}：{}".format(path, exc), code="HOME_IO_ERROR") from exc
    return path


@contextlib.contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """跨进程独占文件锁，保护统计日志并发追加安全。"""
    ensure_private_dir(lock_path.parent)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def append_jsonl_locked(path: Path, record: Dict[str, Any]) -> None:
    """在独占锁保护下安全追加一行 JSONL 记录，完整写满并将文件权限收敛为 0o600。"""
    ensure_private_dir(path.parent)
    lock_path = path.parent / ".usage.lock"
    payload = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        with file_lock(lock_path):
            fd = os.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
            with os.fdopen(fd, "ab") as fp:
                os.chmod(path, 0o600)
                fp.write(payload)
                fp.flush()
                os.fsync(fp.fileno())
    except OSError as exc:
        raise RuntimeToolError("追加日志文件 {} 失败：{}".format(path, exc), code="LOG_WRITE_ERROR") from exc


def validate_ticker(raw: Optional[str]) -> Optional[str]:
    """校验并标准化股票代码（允许 None）。"""
    if raw is None:
        return None
    cleaned = raw.strip().upper()
    if not cleaned:
        raise UsageError("股票代码不能为空", code="INVALID_TICKER")
    if not TICKER_RE.match(cleaned):
        raise UsageError(
            "股票代码格式不合法：{}（仅允许 1-12 位字母/数字/点/连字符）".format(raw),
            code="INVALID_TICKER",
        )
    return cleaned


def validate_model_and_effort(model: str, effort: Optional[str]) -> tuple[str, Optional[str]]:
    """校验模型名与思考深度档位，避免与内置档位后缀冲突。"""
    cleaned_model = (model or "").strip()
    if not cleaned_model or not MODEL_NAME_RE.match(cleaned_model):
        raise UsageError("模型名称不合法：{}".format(model), code="INVALID_MODEL")

    cleaned_effort: Optional[str] = None
    if effort is not None and effort.strip():
        cleaned_effort = effort.strip().lower()
        if cleaned_effort not in VALID_EFFORTS:
            raise UsageError(
                "不支持的思考档位：{}（可选：{}）".format(effort, ", ".join(VALID_EFFORTS)),
                code="INVALID_EFFORT",
            )
        if MODEL_EFFORT_SUFFIX_RE.search(cleaned_model):
            raise UsageError(
                "模型 {} 名称已内置思考档位，不能同时指定 --effort={}（请去掉 --effort 或更换基础模型名）".format(
                    cleaned_model, cleaned_effort
                ),
                code="MODEL_EFFORT_CONFLICT",
            )
    return cleaned_model, cleaned_effort


def validate_timeout(timeout_seconds: int) -> int:
    if isinstance(timeout_seconds, bool) or timeout_seconds < MIN_TIMEOUT_SECONDS or timeout_seconds > MAX_TIMEOUT_SECONDS:
        raise UsageError(
            "超时秒数必须在 {} 至 {} 之间（收到：{}）".format(
                MIN_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS, timeout_seconds
            ),
            code="INVALID_TIMEOUT",
        )
    return timeout_seconds


def sanitize_secret_text(text: str, secrets: Optional[Iterable[str]] = None) -> str:
    """全量将已知密钥和常见 Token 模式脱敏（必须先全量脱敏再做任何截断）。"""
    masked = str(text or "")
    for secret in secrets or ():
        if secret and len(secret) >= 6:
            masked = masked.replace(secret, "***REDACTED***")
    for pattern, repl in _SECRET_PATTERNS:
        masked = pattern.sub(repl, masked)
    return masked


def safe_excerpt(text: str, max_chars: int = 300, secrets: Optional[Iterable[str]] = None) -> str:
    """先全量脱敏、再安全截断，杜绝密钥横跨截断边界泄露。"""
    masked = sanitize_secret_text(text, secrets=secrets).strip()
    if len(masked) <= max_chars:
        return masked
    return masked[:max_chars] + "..."


def truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    """按字符上限安全截断文本，返回 (文本, 是否被截断)。"""
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars] + "\n...[内容过长已自动截断]...", True
