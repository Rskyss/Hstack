"""最小的网络请求封装：只用标准库；任何失败都返回状态码，不抛异常。"""

import http.client
import urllib.error
import urllib.request
from typing import Callable, Dict, Optional, Tuple

# 通用浏览器标识（Yahoo 会拒绝明显的脚本标识）；不含任何使用者信息
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def http_get(url: str, headers: Optional[Dict[str, str]] = None, timeout: int = 30) -> Tuple[int, bytes]:
    """返回 (状态码, 内容)。网络不通时状态码为 0。"""
    h = {"User-Agent": BROWSER_UA}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        # 包括传输中途断开（IncompleteRead 等）：一律当作网络不通，交给调用方按失败处理
        return 0, b""


# 临时错误：网络超时（0）、限流（429）、服务器忙（5xx）。这些值得等一下再试。
RETRY_STATUSES = {0, 429, 500, 502, 503, 504}
RETRY_WAITS = (15, 30, 60)       # 每次重试前等待的秒数
RATE_LIMIT_WAIT = 60             # 被限流时等满一分钟（免费额度按分钟计）


def get_with_retry(fetch: Callable[..., Tuple[int, bytes]], url: str,
                   headers: Optional[Dict[str, str]], sleep: Callable[[float], None]) -> Tuple[int, bytes]:
    """遇到临时错误时最多重试 3 次；仍失败就把最后一次的状态码交给调用方处理。"""
    status, body = fetch(url, headers=headers)
    for wait in RETRY_WAITS:
        if status not in RETRY_STATUSES:
            break
        sleep(RATE_LIMIT_WAIT if status == 429 else wait)
        status, body = fetch(url, headers=headers)
    return status, body
