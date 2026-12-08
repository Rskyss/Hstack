#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 首席投研推理师（AGY + Tavily 双引擎）统一命令行入口。

退出码约定：
  0 - 正常成功
  2 - 外部服务（Tavily / AGY）不可达、超时、鉴权失败、自检未就绪或读写失败
  3 - 命令行参数不合法、状态目录越界、敏感上下文拒绝或模型/档位冲突
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from agy_runner import (
    build_agy_command,
    build_readonly_settings,
    probe_agy_environment,
    resolve_agy_binary_info,
    run_agy_analysis,
)
from common import (
    DEFAULT_MODEL,
    DEFAULT_TIMEOUT_SECONDS,
    DISCLAIMER_ZH,
    EXIT_OK,
    EXIT_RUNTIME,
    EXIT_USAGE,
    MAX_CONTEXT_CHARS,
    VALID_MODES,
    DeepAnalystError,
    RuntimeToolError,
    UsageError,
    append_jsonl_locked,
    ensure_private_dir,
    format_date_cst,
    format_iso_utc,
    now_utc,
    parse_iso_utc,
    resolve_home,
    safe_excerpt,
    safe_float,
    safe_int,
    sanitize_secret_text,
    validate_model_and_effort,
    validate_ticker,
    validate_timeout,
)
from prompts import build_analyst_prompt
from tavily_client import (
    VALID_DEPTHS,
    VALID_TOPICS,
    build_default_finance_query,
    get_tavily_api_key,
    search_tavily,
    validate_search_params,
)

MAX_CONTEXT_FILE_BYTES = 256 * 1024
_SENSITIVE_DIR_PARTS = {".ssh", ".aws", ".gnupg", ".kube", ".docker", ".gemini"}
_SENSITIVE_ROOT_PREFIXES = ("/etc/", "/private/etc/", "/proc/")
_SENSITIVE_NAME_RE = re.compile(
    r"^(?:\.env(?:\..+)?|\.netrc|\.git-credentials|id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?|credentials(?:\..+)?|secrets?(?:\..+)?|.*(?:\.pem|\.key|\.p12|\.pfx))$",
    re.IGNORECASE,
)


class StrictArgumentParser(argparse.ArgumentParser):
    """将 argparse 语法/参数错误统一转为 UsageError（退出码 3），不与运行时错误退出码 2 撞车。"""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise UsageError("命令行参数错误：{}".format(message), code="ARGPARSE_ERROR")


def _parse_csv_list(raw: Optional[str]) -> Optional[List[str]]:
    """区分未传（None，使用默认）与显式空串（[]，清空默认列表）。"""
    if raw is None:
        return None
    if not raw.strip():
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _resolve_target_model(cli_model: Optional[str]) -> str:
    """解析并统一处理模型名（CLI 显式空串报错，环境变量空白回退默认）。"""
    if cli_model is not None:
        cleaned = cli_model.strip()
        if not cleaned:
            raise UsageError("--model 不能为空字符串", code="INVALID_MODEL")
        return cleaned
    env_model = (os.environ.get("DEEP_ANALYST_MODEL") or "").strip()
    return env_model or DEFAULT_MODEL


def _validate_context_file_path(raw_path: str) -> Path:
    path = Path(raw_path).expanduser().resolve()
    path_str = str(path)
    for prefix in _SENSITIVE_ROOT_PREFIXES:
        if path_str.startswith(prefix):
            raise UsageError("安全拒绝：禁止从系统敏感目录读取上下文文件（{}）".format(raw_path), code="SENSITIVE_CONTEXT_PATH")
    for part in path.parts:
        if part in _SENSITIVE_DIR_PARTS:
            raise UsageError("安全拒绝：禁止从凭据目录读取上下文文件（{}）".format(raw_path), code="SENSITIVE_CONTEXT_PATH")
    if _SENSITIVE_NAME_RE.match(path.name):
        raise UsageError("安全拒绝：禁止读取疑似密钥或凭据文件（{}）".format(path.name), code="SENSITIVE_CONTEXT_PATH")
    if not path.is_file():
        raise UsageError("上下文文件不存在或不是常规文件：{}".format(raw_path), code="CONTEXT_FILE_NOT_FOUND")
    return path


def _read_context(context_inline: Optional[str], context_file: Optional[str]) -> Optional[str]:
    chunks: List[str] = []
    if context_inline and context_inline.strip():
        chunks.append(sanitize_secret_text(context_inline.strip()))
    if context_file:
        path = _validate_context_file_path(context_file)
        try:
            size = path.stat().st_size
            if size > MAX_CONTEXT_FILE_BYTES:
                raise UsageError(
                    "上下文文件超出大小上限（{} 字节 > {} 字节），请先精简摘要再传入".format(
                        size, MAX_CONTEXT_FILE_BYTES
                    ),
                    code="CONTEXT_FILE_TOO_LARGE",
                )
            with path.open("rb") as fp:
                raw_bytes = fp.read(MAX_CONTEXT_FILE_BYTES + 1)
            if len(raw_bytes) > MAX_CONTEXT_FILE_BYTES:
                raise UsageError("上下文文件超出大小上限", code="CONTEXT_FILE_TOO_LARGE")
            file_text = raw_bytes.decode("utf-8")
        except UsageError:
            raise
        except (OSError, UnicodeDecodeError) as exc:
            raise RuntimeToolError("读取上下文文件失败：{}".format(exc), code="CONTEXT_READ_ERROR") from exc
        if file_text.strip():
            chunks.append(sanitize_secret_text(file_text.strip()))
    if not chunks:
        return None
    merged = "\n\n".join(chunks)
    if len(merged) > MAX_CONTEXT_CHARS * 2:
        merged = merged[: MAX_CONTEXT_CHARS * 2]
    return merged


def _record_usage(home: Path, record: Dict[str, Any]) -> None:
    """记录脱敏轻量调用日志，用于日度节流和耗时观测；写入失败不中断主结论但打印警告到 stderr。"""
    usage_file = home / "usage.jsonl"
    try:
        append_jsonl_locked(usage_file, record)
    except DeepAnalystError as exc:
        print("警告：记录调用统计失败（{}）".format(exc), file=sys.stderr)


def cmd_search(args: argparse.Namespace) -> Dict[str, Any]:
    now_ts = now_utc()
    res = search_tavily(
        args.query,
        topic=args.topic,
        days=args.days,
        max_results=args.max_results,
        search_depth=args.depth,
        include_domains=_parse_csv_list(args.include_domains),
        exclude_domains=_parse_csv_list(args.exclude_domains),
        include_answer=args.include_answer,
        timeout=args.timeout,
    )
    return {
        "ok": True,
        "command": "search",
        "timestamp_utc": format_iso_utc(now_ts),
        "date_cst": format_date_cst(now_ts),
        "data": res,
        "disclaimer": DISCLAIMER_ZH,
    }


def cmd_analyze(args: argparse.Namespace, home: Path) -> Dict[str, Any]:
    now_ts = now_utc()
    ts_iso = format_iso_utc(now_ts)
    date_cst = format_date_cst(now_ts)

    ticker = validate_ticker(args.ticker) if args.ticker else None
    model_raw = _resolve_target_model(args.model)
    model, effort = validate_model_and_effort(model_raw, args.effort)
    timeout_seconds = validate_timeout(args.timeout)
    validate_search_params(
        days=args.search_days,
        max_results=args.search_results,
        timeout=20,
        topic="news",
        search_depth=args.search_depth,
    )
    context_text = _read_context(args.context, args.context_file)

    web_mode = args.web
    tavily_key = get_tavily_api_key()
    tavily_bundle: Optional[Dict[str, Any]] = None
    tavily_status = "skipped"
    allow_mcp_search = False
    planned_search_query: Optional[str] = None

    if args.dry_run:
        # 预演模式严禁发出任何真实外网请求或消耗配额
        if web_mode == "off":
            tavily_status = "disabled"
            allow_mcp_search = False
        elif web_mode == "mcp":
            tavily_status = "delegated_to_mcp"
            allow_mcp_search = True
        elif web_mode == "tavily":
            planned_search_query = args.search_query or build_default_finance_query(ticker, args.question, args.mode)
            tavily_status = "dry_run_would_call_tavily_api" if tavily_key else "dry_run_missing_tavily_key"
            allow_mcp_search = False
        else:
            if tavily_key:
                planned_search_query = args.search_query or build_default_finance_query(ticker, args.question, args.mode)
                tavily_status = "dry_run_would_call_tavily_api"
                allow_mcp_search = False
            else:
                tavily_status = "no_api_key_use_mcp"
                allow_mcp_search = True

        prompt = build_analyst_prompt(
            question=args.question,
            mode=args.mode,
            ticker=ticker,
            context_text=context_text,
            tavily_bundle=None,
            allow_mcp_search=allow_mcp_search,
        )
        bin_info = resolve_agy_binary_info()
        agy_bin = bin_info.get("binary") or "agy-real"
        cmd_preview = build_agy_command(
            agy_bin,
            "<PROMPT:{} chars>".format(len(prompt)),
            model=model,
            effort=effort,
            timeout_seconds=timeout_seconds,
            settings_path="<SANDBOX_READONLY_SETTINGS>",
        )
        return {
            "ok": True,
            "command": "analyze",
            "dry_run": True,
            "timestamp_utc": ts_iso,
            "date_cst": date_cst,
            "mode": args.mode,
            "ticker": ticker,
            "model": model,
            "effort": effort,
            "web_mode": web_mode,
            "tavily_status": tavily_status,
            "planned_search_query": planned_search_query,
            "allow_mcp_search": allow_mcp_search,
            "uses_dangerous_wrapper": bool(bin_info.get("uses_dangerous_wrapper")),
            "bypassed_wrapper": bool(bin_info.get("bypassed_wrapper")),
            "readonly_settings_preview": build_readonly_settings(allow_mcp_search=allow_mcp_search),
            "command_preview": cmd_preview,
            "prompt_chars": len(prompt),
            "prompt_preview": prompt,
            "disclaimer": DISCLAIMER_ZH,
        }

    if web_mode == "off":
        tavily_status = "disabled"
        allow_mcp_search = False
    elif web_mode == "mcp":
        tavily_status = "delegated_to_mcp"
        allow_mcp_search = True
    elif web_mode == "tavily":
        search_q = args.search_query or build_default_finance_query(ticker, args.question, args.mode)
        tavily_bundle = search_tavily(
            search_q,
            topic="news",
            days=args.search_days,
            max_results=args.search_results,
            search_depth=args.search_depth,
            timeout=20,
        )
        tavily_status = "api_ok"
        allow_mcp_search = False
    else:
        if tavily_key:
            search_q = args.search_query or build_default_finance_query(ticker, args.question, args.mode)
            try:
                tavily_bundle = search_tavily(
                    search_q,
                    topic="news",
                    days=args.search_days,
                    max_results=args.search_results,
                    search_depth=args.search_depth,
                    timeout=20,
                )
                tavily_status = "api_ok"
                allow_mcp_search = False
            except RuntimeToolError as exc:
                tavily_status = "api_failed_fallback_mcp:{}".format(exc.code)
                allow_mcp_search = True
        else:
            tavily_status = "no_api_key_use_mcp"
            allow_mcp_search = True

    prompt = build_analyst_prompt(
        question=args.question,
        mode=args.mode,
        ticker=ticker,
        context_text=context_text,
        tavily_bundle=tavily_bundle,
        allow_mcp_search=allow_mcp_search,
    )

    log_base = {
        "timestamp_utc": ts_iso,
        "date_cst": date_cst,
        "mode": args.mode,
        "ticker": ticker,
        "model": model,
        "web_mode": web_mode,
        "tavily_status": tavily_status,
        "allow_mcp_search": allow_mcp_search,
    }
    try:
        result = run_agy_analysis(
            prompt,
            model=model,
            effort=effort,
            timeout_seconds=timeout_seconds,
            allow_mcp_search=allow_mcp_search,
        )
    except DeepAnalystError as exc:
        _record_usage(
            home,
            {
                **log_base,
                "ok": False,
                "error_code": exc.code,
                "duration_seconds": None,
                "total_tokens": 0,
            },
        )
        raise

    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    total_tokens = safe_int(usage.get("total_tokens"), default=0) or 0
    thinking_tokens = safe_int(usage.get("thinking_tokens"), default=0) or 0
    _record_usage(
        home,
        {
            **log_base,
            "ok": True,
            "error_code": None,
            "duration_seconds": result.get("duration_seconds"),
            "total_tokens": total_tokens,
            "thinking_tokens": thinking_tokens,
        },
    )

    return {
        "ok": True,
        "command": "analyze",
        "dry_run": False,
        "timestamp_utc": ts_iso,
        "date_cst": date_cst,
        "mode": args.mode,
        "ticker": ticker,
        "model": result["model"],
        "effort": result["effort"],
        "web_mode": web_mode,
        "tavily_status": tavily_status,
        "allow_mcp_search": allow_mcp_search,
        "denied_mcps": result.get("denied_mcps") or [],
        "bypassed_wrapper": bool(result.get("bypassed_wrapper")),
        "tavily_sources": [
            {
                "title": r.get("title"),
                "source": r.get("source"),
                "published_date": r.get("published_date"),
                "url": r.get("url"),
            }
            for r in (tavily_bundle.get("results") or [])
        ]
        if tavily_bundle
        else [],
        "duration_seconds": result["duration_seconds"],
        "usage": usage,
        "analysis": result["analysis"],
        "disclaimer": DISCLAIMER_ZH,
    }


def cmd_stats(args: argparse.Namespace, home: Path) -> Dict[str, Any]:
    if isinstance(args.days, bool) or args.days < 1 or args.days > 365:
        raise UsageError("--days 必须在 1 到 365 之间", code="INVALID_DAYS")

    now_ts = now_utc()
    today = format_date_cst(now_ts)
    cutoff_dt = now_ts - dt.timedelta(days=args.days)
    usage_file = home / "usage.jsonl"

    today_rows: List[Dict[str, Any]] = []
    window_rows: List[Dict[str, Any]] = []
    malformed = 0

    if usage_file.is_file():
        try:
            text = usage_file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise RuntimeToolError("读取统计日志失败：{}".format(exc), code="LOG_READ_ERROR") from exc
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                row = json.loads(stripped)
            except json.JSONDecodeError:
                malformed += 1
                continue
            if not isinstance(row, dict):
                malformed += 1
                continue

            ts_parsed = parse_iso_utc(row.get("timestamp_utc"))
            if ts_parsed is None:
                malformed += 1
                continue

            row_date_cst = row.get("date_cst")
            if not isinstance(row_date_cst, str) or not row_date_cst.strip():
                row_date_cst = format_date_cst(ts_parsed)
            if row_date_cst == today:
                today_rows.append(row)
            if ts_parsed >= cutoff_dt:
                window_rows.append(row)

    def _summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        total = len(rows)
        ok_rows = [r for r in rows if r.get("ok") is True]
        durations: List[float] = []
        tokens = 0
        for r in ok_rows:
            dur = safe_float(r.get("duration_seconds"))
            if dur is not None and dur >= 0:
                durations.append(dur)
            tok = safe_int(r.get("total_tokens"), default=0)
            if tok is not None and tok > 0:
                tokens += tok
        by_mode: Dict[str, int] = {}
        for r in rows:
            m = str(r.get("mode") or "unknown")
            by_mode[m] = by_mode.get(m, 0) + 1
        return {
            "calls": total,
            "success": len(ok_rows),
            "failed": total - len(ok_rows),
            "avg_duration_seconds": round(sum(durations) / len(durations), 2) if durations else None,
            "total_tokens": tokens,
            "by_mode": by_mode,
        }

    return {
        "ok": True,
        "command": "stats",
        "scope": "analyze_only",
        "timestamp_utc": format_iso_utc(now_ts),
        "date_cst": today,
        "home": str(home),
        "window_days": args.days,
        "today": _summarize(today_rows),
        "window": _summarize(window_rows),
        "malformed_lines": malformed,
    }


def cmd_selfcheck(args: argparse.Namespace, home: Path) -> Dict[str, Any]:
    now_ts = now_utc()
    target_model, _ = validate_model_and_effort(_resolve_target_model(args.model), None)

    checks: List[Dict[str, Any]] = []
    ready = True

    # 1. Python 版本
    py_ok = sys.version_info >= (3, 9)
    checks.append(
        {
            "name": "python_version",
            "level": "ok" if py_ok else "error",
            "ok": py_ok,
            "detail": "{}.{}.{}".format(sys.version_info.major, sys.version_info.minor, sys.version_info.micro),
            "advice": "" if py_ok else "请升级至 Python 3.9 及以上版本",
        }
    )
    if not py_ok:
        ready = False

    # 2. 状态目录隔离与可写性
    try:
        ensure_private_dir(home)
        home_ok = os.access(home, os.W_OK)
        checks.append(
            {
                "name": "state_home",
                "level": "ok" if home_ok else "error",
                "ok": home_ok,
                "detail": str(home),
                "advice": "" if home_ok else "状态目录不可写，请检查权限或指定 DEEP_ANALYST_HOME",
            }
        )
        if not home_ok:
            ready = False
    except DeepAnalystError as exc:
        ready = False
        checks.append(
            {"name": "state_home", "level": "error", "ok": False, "detail": str(exc), "advice": "请检查 DEEP_ANALYST_HOME"}
        )

    # 3. AGY CLI 安装、危险包装器绕开与安全权限
    agy_info = probe_agy_environment()
    agy_installed = bool(agy_info.get("installed"))
    uses_dangerous_wrapper = bool(agy_info.get("uses_dangerous_wrapper"))
    bypassed_wrapper = bool(agy_info.get("bypassed_wrapper"))
    models = agy_info.get("models") or []
    model_found = target_model in models

    cli_ok = agy_installed and not uses_dangerous_wrapper
    cli_detail = agy_info.get("binary") or "; ".join(agy_info.get("errors") or ["未安装"])
    if bypassed_wrapper:
        cli_detail += "（已自动绕开 --dangerously-skip-permissions 包装器，直连真身）"
    elif uses_dangerous_wrapper:
        cli_detail += "（检测到强制 --dangerously-skip-permissions 包装器且无真身）"
    checks.append(
        {
            "name": "agy_cli",
            "level": "ok" if cli_ok else "error",
            "ok": cli_ok,
            "detail": cli_detail,
            "advice": ""
            if cli_ok
            else "请安装官方 agy CLI，并确保存在未强行跳过权限的 agy-real 可执行文件",
        }
    )
    if not cli_ok:
        ready = False

    # 4. AGY 登录与目标模型可用性（严格门禁：目标模型缺失必须 ready=False）
    auth_ok = agy_installed and len(models) > 0
    model_gate_ok = auth_ok and model_found
    checks.append(
        {
            "name": "agy_target_model",
            "level": "ok" if model_gate_ok else "error",
            "ok": model_gate_ok,
            "detail": (
                "可用模型 {} 个，目标模型 {}：已就绪".format(len(models), target_model)
                if model_gate_ok
                else (
                    "可用模型 {} 个，但目标模型 {} 不在列表中".format(len(models), target_model)
                    if auth_ok
                    else "; ".join(agy_info.get("errors") or ["无法获取模型列表（可能尚未登录 agy）"])
                )
            ),
            "advice": ""
            if model_gate_ok
            else "请运行 `agy` 登录，并用 `agy models` 确认可用模型后配置 DEEP_ANALYST_MODEL 或 --model",
        }
    )
    if not model_gate_ok:
        ready = False

    # 5. Tavily 搜索能力（可选增强，未配置标 warn 不阻塞离线推演）
    tavily_key_present = bool(get_tavily_api_key())
    tavily_mcp_enabled = bool(agy_info.get("tavily_mcp_enabled"))
    tavily_any = tavily_key_present or tavily_mcp_enabled
    checks.append(
        {
            "name": "tavily_search",
            "level": "ok" if tavily_any else "warn",
            "ok": tavily_any,
            "detail": "REST API Key={} | AGY tavily MCP={}".format(
                "已配置" if tavily_key_present else "未配置",
                "已启用" if tavily_mcp_enabled else "未启用",
            ),
            "advice": ""
            if tavily_any
            else "建议配置 TAVILY_API_KEY（免费 1000 次/月）或在 AGY 中启用 tavily MCP 以开启实时财经检索",
        }
    )

    # 6. 非 Tavily MCP 隔离审计提醒
    non_tavily_mcps = agy_info.get("non_tavily_mcps") or []
    checks.append(
        {
            "name": "mcp_isolation_audit",
            "level": "warn" if non_tavily_mcps else "ok",
            "ok": True,
            "detail": (
                "检测到其他已启用 MCP：{}（运行时将通过会话级 --settings 显式 deny 隔离）".format(", ".join(non_tavily_mcps))
                if non_tavily_mcps
                else "未检测到非 Tavily 写型 MCP"
            ),
            "advice": "建议专用运行主机仅保留必要只读 MCP，坚持最小权限原则" if non_tavily_mcps else "",
        }
    )

    # 7. 可选在线实测（严格使用目标模型，绝不偷换 models[0]）
    online_probe: Optional[Dict[str, Any]] = None
    if args.online:
        online_probe = {}
        if tavily_key_present:
            try:
                t_res = search_tavily("US stock market S&P 500 news", topic="news", days=3, max_results=2, timeout=15)
                online_probe["tavily_api"] = {"ok": True, "count": t_res["count"]}
            except DeepAnalystError as exc:
                online_probe["tavily_api"] = {"ok": False, "error": str(exc)}
                ready = False
        if cli_ok and model_gate_ok:
            try:
                a_res = run_agy_analysis(
                    "只回复两个大写字母：OK",
                    model=target_model,
                    timeout_seconds=45,
                    allow_mcp_search=False,
                )
                online_probe["agy_ping"] = {
                    "ok": True,
                    "model": target_model,
                    "duration_seconds": a_res["duration_seconds"],
                    "reply": a_res["analysis"][:60],
                }
            except DeepAnalystError as exc:
                online_probe["agy_ping"] = {"ok": False, "error": str(exc)}
                ready = False
        else:
            online_probe["agy_ping"] = {"ok": False, "error": "前置 AGY 或目标模型未就绪，已跳过在线 ping"}
            ready = False

    return {
        "ok": ready,
        "ready": ready,
        "command": "selfcheck",
        "timestamp_utc": format_iso_utc(now_ts),
        "date_cst": format_date_cst(now_ts),
        "target_model": target_model,
        "target_model_available": model_found,
        "tavily_api_configured": tavily_key_present,
        "tavily_mcp_enabled": tavily_mcp_enabled,
        "non_tavily_mcps": non_tavily_mcps,
        "checks": checks,
        "online_probe": online_probe,
    }


def _render_human_output(payload: Dict[str, Any]) -> str:
    cmd = payload.get("command")
    if cmd == "search":
        data = payload["data"]
        lines = [
            "=== Tavily 财经检索（近 {} 天 · {}）===".format(data.get("days"), data.get("topic")),
            "检索词：{}（共 {} 条）".format(data.get("query"), data.get("count")),
        ]
        if data.get("answer"):
            lines.append("摘要：{}".format(data["answer"]))
        for idx, item in enumerate(data.get("results") or [], start=1):
            lines.append(
                "{}. [{} | {}] {}\n   {}\n   {}".format(
                    idx,
                    item.get("source") or "-",
                    item.get("published_date") or "日期未知",
                    item.get("title") or "",
                    item.get("snippet") or "",
                    item.get("url") or "",
                )
            )
        lines.append("\n注：{}".format(payload.get("disclaimer", "")))
        return "\n".join(lines)

    if cmd == "analyze":
        if payload.get("dry_run"):
            return (
                "=== 首席推理师预演（dry-run，零外网请求、未调用 AGY）===\n"
                "模式：{} | 标的：{} | 模型：{}\n"
                "联网策略：{}（{}，AGY MCP={}，计划检索词={}）\n"
                "命令预览：{}\n"
                "提示词长度：{} 字符\n\n{}".format(
                    payload.get("mode"),
                    payload.get("ticker") or "宏观/综合",
                    payload.get("model"),
                    payload.get("web_mode"),
                    payload.get("tavily_status"),
                    payload.get("allow_mcp_search"),
                    payload.get("planned_search_query") or "-",
                    " ".join(payload.get("command_preview") or []),
                    payload.get("prompt_chars"),
                    payload.get("prompt_preview"),
                )
            )
        lines = [
            "=== 首席投研推理师报告（模式：{} | 模型：{} | 耗时：{}s | 联网：{}）===".format(
                payload.get("mode"),
                payload.get("model"),
                payload.get("duration_seconds"),
                payload.get("tavily_status"),
            ),
            payload.get("analysis") or "",
        ]
        sources = payload.get("tavily_sources") or []
        if sources:
            lines.append("\n--- 预检索新闻参考来源 ---")
            for idx, src in enumerate(sources, start=1):
                lines.append(
                    "{}. {}（{} | {}）{}".format(
                        idx,
                        src.get("title") or "",
                        src.get("source") or "-",
                        src.get("published_date") or "-",
                        src.get("url") or "",
                    )
                )
        lines.append("\n注：{}".format(payload.get("disclaimer", "")))
        return "\n".join(lines)

    if cmd == "stats":
        t = payload["today"]
        w = payload["window"]
        lines = [
            "=== 首席推理师调用统计（仅统计 analyze 推理调用 · 北京时间 {}）===".format(payload.get("date_cst")),
            "今日（自然日）：{} 次（成功 {} / 失败 {}，均耗时 {}s，Tokens：{}）".format(
                t["calls"],
                t["success"],
                t["failed"],
                t["avg_duration_seconds"] if t["avg_duration_seconds"] is not None else "-",
                t["total_tokens"],
            ),
            "近 {} 天（滚动窗口）：{} 次（成功 {} / 失败 {}，均耗时 {}s，Tokens：{}）".format(
                payload.get("window_days"),
                w["calls"],
                w["success"],
                w["failed"],
                w["avg_duration_seconds"] if w["avg_duration_seconds"] is not None else "-",
                w["total_tokens"],
            ),
            "模式分布：{}".format(w["by_mode"] or "无记录"),
        ]
        if payload.get("malformed_lines"):
            lines.append("提示：已自动跳过 {} 条损坏日志行".format(payload["malformed_lines"]))
        return "\n".join(lines)

    if cmd == "selfcheck":
        lines = ["=== 首席投研推理师环境自检（ready={}）===".format(payload.get("ready"))]
        for chk in payload.get("checks") or []:
            lvl = str(chk.get("level") or ("ok" if chk["ok"] else "error")).upper()
            line = "[{}] {}: {}".format(lvl, chk["name"], chk["detail"])
            if chk.get("advice"):
                line += " -> 建议：{}".format(chk["advice"])
            lines.append(line)
        if payload.get("online_probe") is not None:
            lines.append("在线实测：{}".format(json.dumps(payload["online_probe"], ensure_ascii=False)))
        return "\n".join(lines)

    return json.dumps(payload, ensure_ascii=False, indent=2)


def build_parser() -> StrictArgumentParser:
    # 顶层与子命令共享的全局选项，确保 --home / --json 放在前或后都受标准 argparse 与 `--` 保护
    top_global = StrictArgumentParser(add_help=False)
    top_global.add_argument("--home", default=None, help="外部状态目录（默认 DEEP_ANALYST_HOME 或 ~/.deep-analyst）")
    top_global.add_argument("--json", action="store_true", default=False, help="以结构化 JSON 格式输出")

    sub_global = StrictArgumentParser(add_help=False)
    sub_global.add_argument("--home", default=argparse.SUPPRESS, help="外部状态目录（默认 DEEP_ANALYST_HOME 或 ~/.deep-analyst）")
    sub_global.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="以结构化 JSON 格式输出")

    parser = StrictArgumentParser(
        prog="deep_analyst.py",
        parents=[top_global],
        description="AI 首席美股投研推理师（AGY 无头高阶模型 + Tavily 财经检索）",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # 1. search
    p_search = sub.add_parser("search", parents=[sub_global], help="直连 Tavily 检索最新财经新闻（轻量快速，不调 AGY）")
    p_search.add_argument("query", help="英文或中文财经检索词")
    p_search.add_argument("--topic", choices=VALID_TOPICS, default="news", help="检索主题（默认 news）")
    p_search.add_argument("--days", type=int, default=7, help="回看天数（1-365，默认 7）")
    p_search.add_argument("--max-results", type=int, default=6, help="返回条数（1-15，默认 6）")
    p_search.add_argument("--depth", choices=VALID_DEPTHS, default="basic", help="搜索深度（basic/advanced）")
    p_search.add_argument("--include-domains", default=None, help="逗号分隔的优先域名列表")
    p_search.add_argument("--exclude-domains", default=None, help="逗号分隔的排除域名列表（传空串清空默认排除）")
    p_search.add_argument("--include-answer", action="store_true", help="是否附带 Tavily 摘要回答")
    p_search.add_argument("--timeout", type=int, default=20, help="HTTP 超时秒数（1-120，默认 20）")

    # 2. analyze
    p_analyze = sub.add_parser("analyze", parents=[sub_global], help="召唤 AGY 高阶模型执行深度投研推演（只读沙盒隔离）")
    p_analyze.add_argument("--mode", choices=VALID_MODES, default="general", help="投研推理模式")
    p_analyze.add_argument("--ticker", default=None, help="可选股票代码，如 NVDA、TSM")
    p_analyze.add_argument("--question", required=True, help="待推理的核心问题")
    p_analyze.add_argument("--context", default=None, help="内联实数上下文（猎手/期权/日历摘要）")
    p_analyze.add_argument("--context-file", default=None, help="从外部文件读取实数上下文（上限 256KB，拦截敏感路径）")
    p_analyze.add_argument(
        "--web",
        choices=("auto", "tavily", "mcp", "off"),
        default="auto",
        help="联网策略：auto（有 Key 走 API，无 Key 交 AGY MCP）/ tavily / mcp / off",
    )
    p_analyze.add_argument("--search-query", default=None, help="自定义 Tavily 预检索词")
    p_analyze.add_argument("--search-days", type=int, default=7, help="预检索回看天数（1-365，默认 7）")
    p_analyze.add_argument("--search-results", type=int, default=6, help="预检索条数（1-15，默认 6）")
    p_analyze.add_argument("--search-depth", choices=VALID_DEPTHS, default="basic", help="预检索深度")
    p_analyze.add_argument("--model", default=None, help="AGY 模型名（默认 DEEP_ANALYST_MODEL 或 gemini-4-neon-high）")
    p_analyze.add_argument("--effort", default=None, help="思考深度（仅当模型名不含档位后缀时使用）")
    p_analyze.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS, help="推理超时秒数（15-300，默认 90）")
    p_analyze.add_argument("--dry-run", action="store_true", help="仅预演命令、只读策略与 Prompt，不发外网请求")

    # 3. stats
    p_stats = sub.add_parser("stats", parents=[sub_global], help="查看近期 analyze 推理调用次数、耗时与 Token 消耗")
    p_stats.add_argument("--days", type=int, default=7, help="统计窗口天数（1-365，默认 7）")

    # 4. selfcheck
    p_check = sub.add_parser("selfcheck", parents=[sub_global], help="检查 AGY 安装/安全包装器/目标模型、Tavily 配置与状态目录")
    p_check.add_argument("--model", default=None, help="校验指定目标模型是否可用")
    p_check.add_argument("--online", action="store_true", help="执行一次真实轻量连通性测试（严格测目标模型）")

    return parser


def _guess_json_mode(argv: List[str]) -> bool:
    """在 argparse 报错提前中断时，判断是否应输出 JSON 错误包（避开 `--` 之后的文本）。"""
    for tok in argv:
        if tok == "--":
            break
        if tok == "--json":
            return True
    return False


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    json_mode = _guess_json_mode(raw_argv)
    try:
        parser = build_parser()
        args = parser.parse_args(raw_argv)
        json_mode = bool(getattr(args, "json", False))

        # 无论哪个子命令，只要显式传入了 --home 就做合法性校验
        if getattr(args, "home", None) is not None:
            resolved_home = resolve_home(args.home)
        else:
            resolved_home = None

        if args.subcommand == "search":
            payload = cmd_search(args)
        else:
            home = resolved_home if resolved_home is not None else resolve_home(None)
            if args.subcommand == "analyze":
                payload = cmd_analyze(args, home)
            elif args.subcommand == "stats":
                payload = cmd_stats(args, home)
            elif args.subcommand == "selfcheck":
                payload = cmd_selfcheck(args, home)
                if not payload.get("ready"):
                    if json_mode:
                        print(json.dumps(payload, ensure_ascii=False, indent=2))
                    else:
                        print(_render_human_output(payload))
                    return EXIT_RUNTIME
            else:
                raise UsageError("未知子命令：{}".format(args.subcommand))

        if json_mode:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(_render_human_output(payload))
        return EXIT_OK

    except DeepAnalystError as exc:
        err_payload = {
            "ok": False,
            "error_code": exc.code,
            "error": safe_excerpt(str(exc), 400),
            "exit_code": exc.exit_code,
        }
        if json_mode:
            print(json.dumps(err_payload, ensure_ascii=False, indent=2))
        else:
            print("错误 [{}]：{}".format(exc.code, err_payload["error"]), file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        err_payload = {"ok": False, "error_code": "INTERRUPTED", "error": "操作已被中断", "exit_code": EXIT_RUNTIME}
        if json_mode:
            print(json.dumps(err_payload, ensure_ascii=False, indent=2))
        else:
            print("操作已被中断", file=sys.stderr)
        return EXIT_RUNTIME
    except Exception as exc:  # 顶层安全兜底，确保 --json 永远输出合法 JSON 且不泄露未脱敏信息
        err_payload = {
            "ok": False,
            "error_code": "UNEXPECTED_ERROR",
            "error": safe_excerpt(str(exc), 300),
            "exit_code": EXIT_RUNTIME,
        }
        if json_mode:
            print(json.dumps(err_payload, ensure_ascii=False, indent=2))
        else:
            print("未预期错误：{}".format(err_payload["error"]), file=sys.stderr)
        return EXIT_RUNTIME


if __name__ == "__main__":
    sys.exit(main())
