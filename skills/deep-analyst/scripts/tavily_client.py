# -*- coding: utf-8 -*-
"""纯 Python 标准库 Tavily 财经新闻与实时网页检索客户端。"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from common import RuntimeToolError, UsageError, now_utc, safe_excerpt, safe_float

TAVILY_API_URL = "https://api.tavily.com/search"
VALID_TOPICS = ("news", "general")
VALID_DEPTHS = ("basic", "advanced")
MIN_HTTP_TIMEOUT = 1
MAX_HTTP_TIMEOUT = 120
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ERROR_BYTES = 65536
DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?)+$")

# 针对美股投研默认屏蔽常见低质社交/内容农场，允许用户用 --exclude-domains "" 清空
DEFAULT_EXCLUDE_DOMAINS = [
    "pinterest.com",
    "facebook.com",
    "instagram.com",
    "tiktok.com",
]


def get_tavily_api_key(explicit_key: Optional[str] = None) -> Optional[str]:
    """仅从显式参数或运行环境变量读取 Tavily Key，绝不从项目文件读取。"""
    raw = explicit_key if explicit_key is not None else os.environ.get("TAVILY_API_KEY")
    if not raw:
        return None
    cleaned = raw.strip()
    return cleaned or None


def normalize_domain(raw: str) -> str:
    """将用户输入或带协议头/路径的域名规范化为纯 host 并校验合法性。"""
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        raise UsageError("域名过滤项不能为空", code="INVALID_DOMAIN")
    if "://" in cleaned:
        parsed = urllib.parse.urlparse(cleaned)
        host = (parsed.hostname or "").lower()
    else:
        host = cleaned.split("/", 1)[0].split(":", 1)[0].strip().lower()
    if host.startswith("www."):
        host = host[4:]
    if not DOMAIN_RE.match(host):
        raise UsageError("域名格式不合法：{}".format(raw), code="INVALID_DOMAIN")
    return host


def validate_endpoint(endpoint: str) -> str:
    """仅允许 HTTPS 端点（或本地回环地址供测试），阻止 file:// 等危险协议。"""
    parsed = urllib.parse.urlparse((endpoint or "").strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https" and host:
        return endpoint.strip()
    if scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return endpoint.strip()
    raise UsageError("非法的 Tavily API 端点协议或地址：{}".format(endpoint), code="INVALID_ENDPOINT")


def validate_search_params(
    *,
    days: int = 7,
    max_results: int = 6,
    timeout: int = 20,
    topic: str = "news",
    search_depth: str = "basic",
) -> None:
    """统一校验检索数值与枚举边界（在 --web off/mcp 下也可前置复用）。"""
    cleaned_topic = (topic or "news").strip().lower()
    if cleaned_topic not in VALID_TOPICS:
        raise UsageError(
            "不支持的搜索主题 topic：{}（可选：{}）".format(topic, ", ".join(VALID_TOPICS)),
            code="INVALID_TOPIC",
        )
    cleaned_depth = (search_depth or "basic").strip().lower()
    if cleaned_depth not in VALID_DEPTHS:
        raise UsageError(
            "不支持的搜索深度 depth：{}（可选：{}）".format(search_depth, ", ".join(VALID_DEPTHS)),
            code="INVALID_DEPTH",
        )
    if isinstance(days, bool) or days < 1 or days > 365:
        raise UsageError("时间窗口 days 必须在 1 到 365 之间", code="INVALID_DAYS")
    if isinstance(max_results, bool) or max_results < 1 or max_results > 15:
        raise UsageError("结果条数 max_results 必须在 1 到 15 之间", code="INVALID_MAX_RESULTS")
    if isinstance(timeout, bool) or timeout < MIN_HTTP_TIMEOUT or timeout > MAX_HTTP_TIMEOUT:
        raise UsageError(
            "HTTP 超时秒数必须在 {} 到 {} 之间（收到：{}）".format(MIN_HTTP_TIMEOUT, MAX_HTTP_TIMEOUT, timeout),
            code="INVALID_TIMEOUT",
        )


def build_tavily_payload(
    query: str,
    *,
    topic: str = "news",
    days: int = 7,
    max_results: int = 6,
    search_depth: str = "basic",
    include_domains: Optional[List[str]] = None,
    exclude_domains: Optional[List[str]] = None,
    include_answer: bool = False,
) -> Dict[str, Any]:
    """构造并校验 Tavily REST API 请求体。"""
    cleaned_query = (query or "").strip()
    if not cleaned_query:
        raise UsageError("搜索词 query 不能为空", code="EMPTY_QUERY")
    if len(cleaned_query) > 400:
        cleaned_query = cleaned_query[:400]

    validate_search_params(days=days, max_results=max_results, topic=topic, search_depth=search_depth)
    cleaned_topic = topic.strip().lower()
    cleaned_depth = search_depth.strip().lower()

    payload: Dict[str, Any] = {
        "query": cleaned_query,
        "topic": cleaned_topic,
        "search_depth": cleaned_depth,
        "max_results": max_results,
        "include_answer": bool(include_answer),
        "include_images": False,
        "include_raw_content": False,
    }

    if cleaned_topic == "news":
        payload["days"] = days
    else:
        start_date = (now_utc() - dt.timedelta(days=days)).strftime("%Y-%m-%d")
        payload["start_date"] = start_date

    if include_domains is not None:
        norm_inc = [normalize_domain(d) for d in include_domains if d is not None and d.strip()]
        if norm_inc:
            payload["include_domains"] = list(dict.fromkeys(norm_inc))

    if exclude_domains is None:
        final_excludes = list(DEFAULT_EXCLUDE_DOMAINS)
    else:
        final_excludes = [normalize_domain(d) for d in exclude_domains if d is not None and d.strip()]
    if final_excludes:
        payload["exclude_domains"] = list(dict.fromkeys(final_excludes))

    return payload


def _extract_domain(url: str) -> str:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def normalize_tavily_results(raw_data: Dict[str, Any], *, max_snippet_chars: int = 500) -> Dict[str, Any]:
    """清洗并去重 Tavily 返回结果，提取适合投研分析的干净字段。"""
    raw_results = raw_data.get("results")
    if raw_results is None:
        raw_results = []
    if not isinstance(raw_results, list):
        raise RuntimeToolError("Tavily API 响应结构异常（results 不是列表）", code="TAVILY_PARSE_ERROR")

    seen_urls = set()
    items: List[Dict[str, Any]] = []
    for row in raw_results:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "").strip()
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)

        title = " ".join(str(row.get("title") or "").split())
        snippet = " ".join(str(row.get("content") or "").split())
        if len(snippet) > max_snippet_chars:
            snippet = snippet[:max_snippet_chars] + "..."

        score_num = safe_float(row.get("score"))
        score = round(score_num, 4) if score_num is not None else None

        items.append(
            {
                "title": title,
                "url": url,
                "source": _extract_domain(url),
                "published_date": str(row.get("published_date") or "").strip() or None,
                "score": score,
                "snippet": snippet,
            }
        )

    answer = str(raw_data.get("answer") or "").strip() or None
    return {
        "query": str(raw_data.get("query") or ""),
        "answer": answer,
        "count": len(items),
        "results": items,
    }


def search_tavily(
    query: str,
    *,
    api_key: Optional[str] = None,
    topic: str = "news",
    days: int = 7,
    max_results: int = 6,
    search_depth: str = "basic",
    include_domains: Optional[List[str]] = None,
    exclude_domains: Optional[List[str]] = None,
    include_answer: bool = False,
    timeout: int = 20,
    endpoint: str = TAVILY_API_URL,
) -> Dict[str, Any]:
    """执行 Tavily 搜索并返回标准化结构；所有异常与错误文本强制先全量脱敏再截断。"""
    safe_endpoint = validate_endpoint(endpoint)
    validate_search_params(days=days, max_results=max_results, timeout=timeout, topic=topic, search_depth=search_depth)

    payload = build_tavily_payload(
        query,
        topic=topic,
        days=days,
        max_results=max_results,
        search_depth=search_depth,
        include_domains=include_domains,
        exclude_domains=exclude_domains,
        include_answer=include_answer,
    )

    key = get_tavily_api_key(api_key)
    if not key:
        raise RuntimeToolError(
            "未配置环境变量 TAVILY_API_KEY，无法直连 Tavily REST API（可在 tavily.com 免费申请）",
            code="TAVILY_KEY_MISSING",
        )

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        safe_endpoint,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": "Bearer {}".format(key),
            "User-Agent": "deep-analyst-skill/1.0",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw_bytes) > MAX_RESPONSE_BYTES:
                raise RuntimeToolError("Tavily API 响应体超出安全大小上限", code="TAVILY_RESPONSE_TOO_LARGE")
    except urllib.error.HTTPError as exc:
        err_text = ""
        try:
            err_text = exc.read(MAX_ERROR_BYTES).decode("utf-8", errors="replace")
        except Exception:
            pass
        safe_err = safe_excerpt(err_text, max_chars=260, secrets=[key])
        safe_reason = safe_excerpt(str(exc.reason or ""), max_chars=120, secrets=[key])
        if exc.code in (401, 403):
            raise RuntimeToolError(
                "Tavily API 鉴权失败（HTTP {}），请检查 TAVILY_API_KEY 是否有效".format(exc.code),
                code="TAVILY_AUTH_ERROR",
            ) from exc
        if exc.code == 429:
            raise RuntimeToolError(
                "Tavily API 触发限流或免费额度已用尽（HTTP 429）",
                code="TAVILY_RATE_LIMIT",
            ) from exc
        raise RuntimeToolError(
            "Tavily API 返回异常 HTTP {}：{}".format(exc.code, safe_err or safe_reason or "未知错误"),
            code="TAVILY_HTTP_ERROR",
        ) from exc
    except (socket.timeout, TimeoutError) as exc:
        raise RuntimeToolError("连接 Tavily API 超时（{} 秒）".format(timeout), code="TAVILY_TIMEOUT") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise RuntimeToolError("连接 Tavily API 超时（{} 秒）".format(timeout), code="TAVILY_TIMEOUT") from exc
        safe_reason = safe_excerpt(str(exc.reason), max_chars=240, secrets=[key])
        raise RuntimeToolError("连接 Tavily API 失败：{}".format(safe_reason), code="TAVILY_NETWORK_ERROR") from exc
    except (http.client.HTTPException, ssl.SSLError, OSError) as exc:
        safe_reason = safe_excerpt(str(exc), max_chars=240, secrets=[key])
        raise RuntimeToolError("连接 Tavily API 发生传输异常：{}".format(safe_reason), code="TAVILY_NETWORK_ERROR") from exc

    try:
        raw_data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeToolError("Tavily API 返回了无法解析的 JSON 响应", code="TAVILY_PARSE_ERROR") from exc

    if not isinstance(raw_data, dict):
        raise RuntimeToolError("Tavily API 响应结构异常（非对象）", code="TAVILY_PARSE_ERROR")

    normalized = normalize_tavily_results(raw_data)
    normalized["topic"] = payload["topic"]
    normalized["days"] = days
    normalized["search_depth"] = payload["search_depth"]
    return normalized


def build_default_finance_query(ticker: Optional[str], question: str, mode: str) -> str:
    """当用户未单独传 --search-query 时，根据标的与模式自动拼装英文财经检索词。"""
    mode_hints = {
        "debunk": "stock drop news earnings guidance investigation downgrade",
        "devils-advocate": "stock bear case risks valuation downgrade headwinds",
        "earnings": "earnings results guidance conference call margin outlook",
        "general": "stock news outlook market catalysts",
    }
    hint = mode_hints.get(mode, mode_hints["general"])
    if ticker:
        return "{} {}".format(ticker, hint)
    cleaned = " ".join((question or "").split())[:120]
    return cleaned or "US stock market Fed CPI macro news"


def format_tavily_for_prompt(search_bundle: Optional[Dict[str, Any]]) -> str:
    """把 Tavily 搜索结果格式化为结构化、带来源和时间的只读证据块。"""
    if not search_bundle:
        return ""
    results = search_bundle.get("results") or []
    if not results:
        return "（Tavily 预检索未返回匹配新闻，请如实注明信源不足。）"

    lines = [
        "检索词：{}".format(search_bundle.get("query") or ""),
        "时间范围：近 {} 天（主题：{}）".format(
            search_bundle.get("days", "-"), search_bundle.get("topic", "news")
        ),
    ]
    for idx, item in enumerate(results, start=1):
        pub = item.get("published_date") or "日期未标注"
        src = item.get("source") or "未知来源"
        lines.append(
            "[{idx}] {title} | 来源：{src} | 时间：{pub}\n    摘要：{snippet}\n    链接：{url}".format(
                idx=idx,
                title=item.get("title") or "无标题",
                src=src,
                pub=pub,
                snippet=item.get("snippet") or "无摘要",
                url=item.get("url") or "",
            )
        )
    return "\n".join(lines)
