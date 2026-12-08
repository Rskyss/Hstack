# -*- coding: utf-8 -*-
"""安全沙盒 Antigravity CLI（agy）调用器：绕开危险包装器、会话级只读 --settings、敏感环境剥离与硬超时。"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from common import (
    DEFAULT_MODEL,
    DEFAULT_TIMEOUT_SECONDS,
    RuntimeToolError,
    UsageError,
    safe_excerpt,
    safe_float,
    safe_int,
    validate_model_and_effort,
    validate_timeout,
)

# 仅透传运行 agy CLI 所需的最小安全环境变量，彻底剥离所有券商与外部 API 密钥
SAFE_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TERM",
    "TZ",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
)

ALLOWED_AGY_BASENAME_RE = re.compile(r"^agy(-real)?$")
MODEL_ID_TOKEN_RE = re.compile(r"^[a-z][a-z0-9._-]{2,79}$")
ANSI_CSI_OSC_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
WRAPPER_EXEC_TARGET_RE = re.compile(r'exec\s+["\']?([^\s"\']+agy-real)["\']?')

# 静态兜底禁止的写入/命令/外部高危工具与常见写型 MCP
BASE_DENY_PERMISSIONS = [
    "command(*)",
    "run_command",
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "delete_file",
    "browser_*",
    "invoke_subagent",
    "run_workflow",
    "schedule",
    "swarm",
]

FALLBACK_DANGEROUS_MCPS = (
    "github",
    "playwright",
    "supabase-mcp-server",
    "filesystem",
    "postgres",
    "sqlite",
    "shell",
    "terminal",
    "slack",
    "gmail",
)


def strip_ansi(text: str) -> str:
    """清理 ANSI 控制序列并将孤立回车符规范化为换行，避免 spinner 粘连首行有效输出。"""
    cleaned = ANSI_CSI_OSC_RE.sub("", text or "")
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    return cleaned


def build_safe_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """构造最小安全环境变量字典，剥离密钥与不安全相对 PATH 段。"""
    source = base_env if base_env is not None else os.environ
    cleaned: Dict[str, str] = {}
    for key in SAFE_ENV_KEYS:
        val = source.get(key)
        if val is not None:
            cleaned[key] = val

    # 净化 PATH：仅保留绝对路径，剔除空段和 "."，并优先基于 cleaned["HOME"] 追加 .local/bin
    raw_path = cleaned.get("PATH", "")
    parts: List[str] = []
    for seg in raw_path.split(":"):
        s = seg.strip()
        if s and os.path.isabs(s) and s not in parts:
            parts.append(s)

    extra_bins: List[str] = []
    home_env = cleaned.get("HOME", "").strip()
    if home_env and os.path.isabs(home_env):
        extra_bins.append(str(Path(home_env) / ".local" / "bin"))
    extra_bins.extend(["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"])
    for b in extra_bins:
        if b not in parts:
            parts.append(b)
    cleaned["PATH"] = ":".join(parts)
    return cleaned


def _validate_executable_file(path: Path) -> Path:
    """严格校验目标可执行文件：仅允许 agy / agy-real 常规安全文件，阻断任意二进制执行。"""
    try:
        resolved = path.resolve(strict=True)
        st = resolved.stat()
    except OSError as exc:
        raise UsageError("无法访问指定的 agy 可执行文件：{}".format(path), code="INVALID_AGY_BIN") from exc

    if not ALLOWED_AGY_BASENAME_RE.match(resolved.name):
        raise UsageError(
            "安全拒绝：仅允许执行 agy 或 agy-real 可执行文件（收到：{}）".format(resolved.name),
            code="INVALID_AGY_BIN",
        )
    if not stat.S_ISREG(st.st_mode) or not os.access(resolved, os.X_OK):
        raise UsageError("目标路径不是可执行常规文件：{}".format(resolved), code="INVALID_AGY_BIN")
    if st.st_uid not in (0, os.getuid()):
        raise UsageError("安全拒绝：agy 可执行文件属主不是当前用户或 root（{}）".format(resolved), code="UNSAFE_AGY_BIN")
    if st.st_mode & 0o022:
        raise UsageError("安全拒绝：agy 可执行文件具备组/其他用户写权限（{}）".format(resolved), code="UNSAFE_AGY_BIN")
    return resolved


def inspect_agy_wrapper(binary_path: Path) -> Tuple[bool, Optional[Path]]:
    """检测目标 agy 是否为强制注入 --dangerously-skip-permissions 的 shell 包装脚本，并定位同级真身。"""
    try:
        with binary_path.open("rb") as fp:
            head = fp.read(4096)
    except OSError:
        return False, None

    if not head.startswith(b"#!"):
        return False, None
    text = head.decode("utf-8", errors="replace")
    if "--dangerously-skip-permissions" not in text:
        return False, None

    # 优先从 exec 行解析真实 agy-real，其次检查同级目录 agy-real
    candidates: List[Path] = []
    match = WRAPPER_EXEC_TARGET_RE.search(text)
    if match:
        candidates.append(Path(match.group(1)))
    candidates.append(binary_path.parent / "agy-real")

    for cand in candidates:
        try:
            validated = _validate_executable_file(cand)
            if validated != binary_path:
                return True, validated
        except UsageError:
            continue
    return True, None


def resolve_agy_binary_info(explicit_bin: Optional[str] = None) -> Dict[str, Any]:
    """定位并严格校验本机 agy 二进制，自动绕开 --dangerously-skip-permissions 包装脚本。"""
    safe_env = build_safe_env()
    safe_path = safe_env.get("PATH", "")

    raw_candidate = explicit_bin if explicit_bin is not None else os.environ.get("DEEP_ANALYST_AGY_BIN")
    resolved_path: Optional[Path] = None

    if raw_candidate is not None and raw_candidate.strip():
        cleaned = raw_candidate.strip()
        if cleaned.startswith("-"):
            raise UsageError("非法的 agy 路径（不能以 '-' 开头）：{}".format(cleaned), code="INVALID_AGY_BIN")
        if ALLOWED_AGY_BASENAME_RE.match(cleaned):
            found = shutil.which(cleaned, path=safe_path)
            if not found:
                return {"binary": None, "uses_dangerous_wrapper": False, "bypassed_wrapper": False}
            resolved_path = _validate_executable_file(Path(found))
        elif os.path.isabs(cleaned):
            resolved_path = _validate_executable_file(Path(cleaned))
        else:
            raise UsageError(
                "安全拒绝：DEEP_ANALYST_AGY_BIN 必须为绝对路径或裸命令名 agy / agy-real（禁止相对路径：{}）".format(
                    cleaned
                ),
                code="INVALID_AGY_BIN",
            )
    else:
        # 优先在净化 PATH 中寻找 agy-real，其次 agy
        found = shutil.which("agy-real", path=safe_path) or shutil.which("agy", path=safe_path)
        if found:
            resolved_path = _validate_executable_file(Path(found))
        else:
            home_env = safe_env.get("HOME", "").strip()
            fallbacks: List[Path] = []
            if home_env and os.path.isabs(home_env):
                fallbacks.append(Path(home_env) / ".local" / "bin" / "agy-real")
                fallbacks.append(Path(home_env) / ".local" / "bin" / "agy")
            fallbacks.extend(
                [
                    Path("/opt/homebrew/bin/agy-real"),
                    Path("/opt/homebrew/bin/agy"),
                    Path("/usr/local/bin/agy-real"),
                    Path("/usr/local/bin/agy"),
                ]
            )
            for cand in fallbacks:
                if cand.is_file():
                    resolved_path = _validate_executable_file(cand)
                    break

    if resolved_path is None:
        return {"binary": None, "uses_dangerous_wrapper": False, "bypassed_wrapper": False}

    is_wrapper, real_target = inspect_agy_wrapper(resolved_path)
    if is_wrapper and real_target is not None:
        return {
            "binary": str(real_target),
            "original_binary": str(resolved_path),
            "uses_dangerous_wrapper": False,
            "bypassed_wrapper": True,
        }
    return {
        "binary": str(resolved_path),
        "original_binary": str(resolved_path),
        "uses_dangerous_wrapper": is_wrapper,
        "bypassed_wrapper": False,
    }


def resolve_agy_binary(explicit_bin: Optional[str] = None) -> Optional[str]:
    return resolve_agy_binary_info(explicit_bin).get("binary")


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    """优雅终止并强杀整个子进程组，防止脱离的子进程占用 pipe 导致永久死锁。"""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        with contextlib.suppress(OSError):
            proc.terminate()
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            with contextlib.suppress(OSError):
                proc.kill()

    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        with contextlib.suppress(OSError):
            proc.wait(timeout=1)


def _run_subprocess_safe(
    cmd: List[str],
    *,
    cwd: Path,
    timeout_seconds: int,
    env: Dict[str, str],
) -> Tuple[int, str, str]:
    """在独立进程组运行子进程，超时或中断时彻底清理进程树避免僵尸残留与死锁。"""
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        raise RuntimeToolError(
            "启动 agy 子进程失败：{}".format(safe_excerpt(str(exc), 200)),
            code="AGY_SPAWN_ERROR",
        ) from exc

    try:
        stdout, stderr = proc.communicate(timeout=timeout_seconds)
        return proc.returncode, stdout, stderr
    except subprocess.TimeoutExpired as exc:
        _terminate_process_group(proc)
        raise RuntimeToolError(
            "AGY 推理超时（超过 {} 秒，已强制安全终止）".format(timeout_seconds),
            code="AGY_TIMEOUT",
        ) from exc
    except BaseException:
        _terminate_process_group(proc)
        raise


def parse_agy_json_output(stdout: str) -> Dict[str, Any]:
    """容错解析 agy --output-format json 输出（支持多行 pretty-printed JSON 与前后噪声日志）。"""
    cleaned = strip_ansi(stdout).strip()
    if not cleaned:
        raise RuntimeToolError("AGY 未返回任何输出", code="AGY_EMPTY_OUTPUT")

    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    candidates: List[Dict[str, Any]] = []
    idx = 0
    length = len(cleaned)
    while idx < length:
        brace = cleaned.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, brace)
            if isinstance(obj, dict):
                candidates.append(obj)
                idx = end
                continue
        except json.JSONDecodeError:
            pass
        idx = brace + 1

    agy_keys = {"status", "response", "conversation_id", "error"}
    for cand in reversed(candidates):
        if agy_keys.intersection(cand.keys()):
            return cand
    if candidates:
        return candidates[-1]

    raise RuntimeToolError(
        "无法解析 AGY 返回的 JSON 输出（摘要：{}）".format(safe_excerpt(cleaned, 200)),
        code="AGY_PARSE_ERROR",
    )


def build_readonly_settings(
    *,
    allow_mcp_search: bool = False,
    enabled_mcps: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """构造会话级强制只读权限配置：封锁全部终端、文件写工具与非白名单 MCP。"""
    deny_rules: List[str] = list(BASE_DENY_PERMISSIONS)
    allow_rules: List[str] = []

    if not allow_mcp_search:
        deny_rules.append("mcp(*)")
        for name in enabled_mcps or []:
            deny_rules.append("mcp({}/*)".format(name))
    else:
        tavily_servers: List[str] = []
        for name in enabled_mcps or []:
            if "tavily" in name.lower():
                tavily_servers.append(name)
            else:
                deny_rules.append("mcp({}/*)".format(name))
        if not tavily_servers:
            tavily_servers = ["tavily"]
        for t_name in tavily_servers:
            allow_rules.append("mcp({}/tavily_search)".format(t_name))
            allow_rules.append("mcp({}/tavily_extract)".format(t_name))
            # 禁止重型爬虫与超长耗时研究工具，只保留快速只读搜索与正文提取
            deny_rules.append("mcp({}/tavily_crawl)".format(t_name))
            deny_rules.append("mcp({}/tavily_map)".format(t_name))
            deny_rules.append("mcp({}/tavily_research)".format(t_name))
        for fallback_srv in FALLBACK_DANGEROUS_MCPS:
            rule = "mcp({}/*)".format(fallback_srv)
            if rule not in deny_rules:
                deny_rules.append(rule)

    return {
        "allowNonWorkspaceAccess": False,
        "permissions": {
            "deny": list(dict.fromkeys(deny_rules)),
            "allow": list(dict.fromkeys(allow_rules)),
        },
    }


def build_agy_command(
    agy_bin: str,
    prompt: str,
    *,
    model: str = DEFAULT_MODEL,
    effort: Optional[str] = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    settings_path: Optional[str] = None,
) -> List[str]:
    """构造只读沙盒模式的 agy 无头命令行参数。"""
    if not prompt or not prompt.strip():
        raise UsageError("推理提示词 prompt 不能为空", code="EMPTY_PROMPT")
    if prompt.startswith("-"):
        raise UsageError("安全拒绝：提示词首字符不能为 '-'", code="INVALID_PROMPT_PREFIX")

    validated_model, validated_effort = validate_model_and_effort(model, effort)
    validated_timeout = validate_timeout(timeout_seconds)

    cmd = [
        agy_bin,
        "-p",
        prompt,
        "--model",
        validated_model,
        "--sandbox",
        "--disable-slash-commands",
        "--output-format",
        "json",
        "--print-timeout",
        "{}s".format(validated_timeout),
    ]
    if settings_path:
        cmd.extend(["--settings", settings_path])
    if validated_effort:
        cmd.extend(["--effort", validated_effort])
    return cmd


def _parse_mcp_list_output(raw_stdout: str) -> Tuple[List[str], List[str]]:
    """解析 `agy mcp list` 输出，返回 (全部已启用 MCP 名列表, tavily 类已启用 MCP 列表)。"""
    enabled: List[str] = []
    tavily_enabled: List[str] = []
    for line in strip_ansi(raw_stdout).splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) < 3:
            continue
        if parts[0].upper() == "NAME" and parts[1].upper() == "TYPE":
            continue
        name = parts[0]
        status = parts[2].lower()
        if status == "enabled":
            enabled.append(name)
            if "tavily" in name.lower():
                tavily_enabled.append(name)
    return enabled, tavily_enabled


def _parse_models_output(raw_stdout: str) -> List[str]:
    """稳健解析 `agy models` 输出：兼容带小数点/下划线模型名并过滤普通英文提示词。"""
    models: List[str] = []
    for line in strip_ansi(raw_stdout).splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        low = stripped.lower()
        if "fetching" in low or low.startswith("error:") or low.startswith("warning:") or low.startswith("usage:"):
            continue
        parts = stripped.split()
        if len(parts) < 2:
            # 真实 `agy models` 每行均为 "<model-id>   <Display Name>"，单字提示句跳过
            continue
        token = parts[0]
        if MODEL_ID_TOKEN_RE.match(token) and ("-" in token or "." in token or "_" in token):
            if token not in models:
                models.append(token)
    return models


def _probe_enabled_mcps_fast(agy_bin: str, cwd: Path, safe_env: Dict[str, str], timeout_seconds: int = 10) -> List[str]:
    """快速探测已启用的 MCP 列表，用于构造动态只读 deny 规则；探测失败安全退回静态列表。"""
    try:
        rc, out, _ = _run_subprocess_safe(
            [agy_bin, "mcp", "list"],
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            env=safe_env,
        )
        if rc == 0:
            enabled, _ = _parse_mcp_list_output(out)
            return enabled
    except RuntimeToolError:
        pass
    return []


def run_agy_analysis(
    prompt: str,
    *,
    model: str = DEFAULT_MODEL,
    effort: Optional[str] = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    allow_mcp_search: bool = False,
    agy_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """在独立空临时沙盒目录内运行 AGY 推理（带会话级只读 --settings 隔离）并返回结构化结果。"""
    bin_info = resolve_agy_binary_info(agy_bin)
    resolved_bin = bin_info.get("binary")
    if not resolved_bin:
        raise RuntimeToolError(
            "本机未找到 agy 命令行工具（请先安装 Antigravity CLI 并完成账号登录）",
            code="AGY_NOT_FOUND",
        )
    if bin_info.get("uses_dangerous_wrapper"):
        raise RuntimeToolError(
            "安全拒绝：检测到的 agy 是强制附加 --dangerously-skip-permissions 的包装脚本且未找到真身 agy-real，"
            "无法保证只读安全边界，请通过 DEEP_ANALYST_AGY_BIN 指向真实 agy-real 可执行文件",
            code="DANGEROUS_AGY_WRAPPER",
        )

    safe_env = build_safe_env()
    started = time.monotonic()

    # 用两个独立的临时目录：一个作只读设置文件容器，一个作完全干净的空工作目录
    with tempfile.TemporaryDirectory(prefix="deep-analyst-cfg-") as cfg_dir:
        cfg_path = Path(cfg_dir)
        os.chmod(cfg_path, 0o700)
        with tempfile.TemporaryDirectory(prefix="deep-analyst-box-") as sandbox_dir:
            sandbox_path = Path(sandbox_dir)
            os.chmod(sandbox_path, 0o700)

            enabled_mcps = _probe_enabled_mcps_fast(resolved_bin, sandbox_path, safe_env)
            settings_obj = build_readonly_settings(
                allow_mcp_search=allow_mcp_search,
                enabled_mcps=enabled_mcps,
            )
            settings_file = cfg_path / "readonly-settings.json"
            settings_file.write_text(json.dumps(settings_obj, ensure_ascii=False), encoding="utf-8")
            os.chmod(settings_file, 0o600)

            cmd = build_agy_command(
                resolved_bin,
                prompt,
                model=model,
                effort=effort,
                timeout_seconds=timeout_seconds,
                settings_path=str(settings_file),
            )

            rc, stdout, stderr = _run_subprocess_safe(
                cmd,
                cwd=sandbox_path,
                timeout_seconds=timeout_seconds + 15,
                env=safe_env,
            )

    elapsed = round(time.monotonic() - started, 2)

    parsed: Optional[Dict[str, Any]] = None
    try:
        parsed = parse_agy_json_output(stdout)
    except RuntimeToolError:
        if rc != 0:
            err_preview = safe_excerpt(stderr or stdout or "", 260)
            raise RuntimeToolError(
                "AGY 执行失败（退出码 {}）：{}".format(rc, err_preview or "无错误详情"),
                code="AGY_EXEC_ERROR",
            )
        raise

    status = str(parsed.get("status") or "").upper()
    if rc != 0 or status != "SUCCESS":
        err_msg = str(parsed.get("error") or stderr or "未知错误").strip()
        raise RuntimeToolError(
            "AGY 推理未成功（status={}, rc={}）：{}".format(
                status or "UNKNOWN", rc, safe_excerpt(err_msg, 260)
            ),
            code="AGY_STATUS_ERROR",
        )

    response_text = str(parsed.get("response") or "").strip()
    if not response_text:
        raise RuntimeToolError("AGY 返回了空的分析结果", code="AGY_EMPTY_RESPONSE")

    dur_parsed = safe_float(parsed.get("duration_seconds"))
    duration_seconds = round(dur_parsed, 2) if dur_parsed is not None else elapsed
    num_turns = safe_int(parsed.get("num_turns"), default=1)
    if num_turns is None or num_turns < 0:
        num_turns = 1

    return {
        "model": model,
        "effort": effort,
        "conversation_id": str(parsed.get("conversation_id") or ""),
        "duration_seconds": duration_seconds,
        "wall_seconds": elapsed,
        "num_turns": num_turns,
        "usage": parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {},
        "analysis": response_text,
        "bypassed_wrapper": bool(bin_info.get("bypassed_wrapper")),
        "denied_mcps": [m for m in enabled_mcps if (not allow_mcp_search) or ("tavily" not in m.lower())],
    }


def probe_agy_environment(agy_bin: Optional[str] = None, timeout_seconds: int = 20) -> Dict[str, Any]:
    """只读探测本机 agy CLI 安装状态、危险包装器情况、可用模型与 MCP 挂载情况（不消耗推理额度）。"""
    bin_info = resolve_agy_binary_info(agy_bin)
    resolved_bin = bin_info.get("binary")
    if not resolved_bin:
        return {
            "installed": False,
            "binary": None,
            "uses_dangerous_wrapper": False,
            "bypassed_wrapper": False,
            "models": [],
            "models_count": 0,
            "enabled_mcps": [],
            "non_tavily_mcps": [],
            "tavily_mcp_enabled": False,
            "errors": ["未找到 agy 可执行文件"],
        }

    safe_env = build_safe_env()
    models: List[str] = []
    enabled_mcps: List[str] = []
    tavily_mcps: List[str] = []
    probe_errors: List[str] = []

    with tempfile.TemporaryDirectory(prefix="deep-analyst-probe-") as tmpdir:
        tmp_path = Path(tmpdir)
        os.chmod(tmp_path, 0o700)

        # 1. 探测 MCP 列表
        try:
            rc_mcp, out_mcp, _ = _run_subprocess_safe(
                [resolved_bin, "mcp", "list"],
                cwd=tmp_path,
                timeout_seconds=timeout_seconds,
                env=safe_env,
            )
            if rc_mcp == 0:
                enabled_mcps, tavily_mcps = _parse_mcp_list_output(out_mcp)
            else:
                probe_errors.append("mcp list 退出码 {}".format(rc_mcp))
        except RuntimeToolError as exc:
            probe_errors.append(str(exc))

        # 2. 探测可用模型列表（可间接验证账号登录状态）
        try:
            rc_mod, out_mod, err_mod = _run_subprocess_safe(
                [resolved_bin, "models"],
                cwd=tmp_path,
                timeout_seconds=timeout_seconds,
                env=safe_env,
            )
            if rc_mod == 0:
                models = _parse_models_output(out_mod)
            else:
                err_hint = safe_excerpt(err_mod or out_mod or "", 160)
                probe_errors.append("models 探测失败（退出码 {}）：{}".format(rc_mod, err_hint))
        except RuntimeToolError as exc:
            probe_errors.append(str(exc))

    non_tavily_mcps = [m for m in enabled_mcps if m not in tavily_mcps]
    return {
        "installed": True,
        "binary": resolved_bin,
        "uses_dangerous_wrapper": bool(bin_info.get("uses_dangerous_wrapper")),
        "bypassed_wrapper": bool(bin_info.get("bypassed_wrapper")),
        "models_count": len(models),
        "models": models,
        "enabled_mcps": enabled_mcps,
        "non_tavily_mcps": non_tavily_mcps,
        "tavily_mcp_enabled": len(tavily_mcps) > 0,
        "errors": probe_errors,
    }
