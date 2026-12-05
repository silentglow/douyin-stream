"""B站 Cookie 自检。

B站对携带过期 ``SESSDATA`` 或陈旧 ``buvid3`` / ``DedeUserID`` 的请求会返回
``HTTP 412 Precondition Failed``。如果账号池里留着一份过期 Cookie，下载器会把它
附加到每个请求上，结果连公开视频都无法下载，而错误信息只有一句 412，很难看出
是 Cookie 过期导致的。

这里的自检在下载前请求 B站登录态接口 ``x/web-interface/nav``：

- ``code == 0`` 且 ``data.isLogin == true``：Cookie 仍处于登录态；
- ``code == -101``（账号未登录）/ ``isLogin == false``：Cookie 已失效；
- ``HTTP 412/403``：请求被风控拦截。

下载器据此在 Cookie 失效时回退到匿名下载（公开视频仍可下载，只是清晰度受限），
并给出「请重新导入 Cookie」的明确提示，而不是让整批任务因 412 失败。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

logger = logging.getLogger(__name__)

NAV_ENDPOINT = "https://api.bilibili.com/x/web-interface/nav"
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

STATUS_VALID = "valid"
STATUS_EXPIRED = "expired"
STATUS_BLOCKED = "blocked"
STATUS_MISSING = "missing"
STATUS_ERROR = "error"

# 同一份 Cookie 在短时间内不必反复请求 nav（一次同步可能触发多次下载）。
_CACHE_TTL_SECONDS = 300.0
_cache: dict[str, tuple[float, BilibiliCookieCheckResult]] = {}


@dataclass(frozen=True)
class BilibiliCookieCheckResult:
    """B站 Cookie 自检结果。"""

    valid: bool
    status: str
    message: str
    http_status: int | None = None
    mid: str = ""
    nickname: str = ""

    def to_dict(self) -> dict:
        return {
            "valid": self.valid,
            "status": self.status,
            "message": self.message,
            "http_status": self.http_status,
            "mid": self.mid,
            "nickname": self.nickname,
        }


def parse_cookie_string(cookie: str) -> dict[str, str]:
    """把 Cookie 字符串解析为 ``{小写键: 值}`` 映射。"""
    result: dict[str, str] = {}
    for chunk in (cookie or "").split(";"):
        if "=" not in chunk:
            continue
        key, _, value = chunk.partition("=")
        key = key.strip().lower()
        if key:
            result[key] = value.strip()
    return result


def inspect_cookie_structure(cookie: str) -> list[str]:
    """返回 Cookie 中缺失的登录态关键字段。"""
    keys = parse_cookie_string(cookie)
    missing: list[str] = []
    if "sessdata" not in keys:
        missing.append("SESSDATA")
    return missing


def _build_opener(proxy: str | None) -> urllib.request.OpenerDirector:
    """按与下载器一致的代理语义构建 opener。

    ``None``：沿用环境/系统代理；``""``：强制直连；其它：显式代理地址。
    """
    if proxy is None:
        return urllib.request.build_opener()
    if proxy == "":
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))


def _interpret_response(http_status: int, body: str) -> BilibiliCookieCheckResult:
    if http_status == 412 or http_status == 403:
        return BilibiliCookieCheckResult(
            False,
            STATUS_BLOCKED,
            f"B站接口返回 {http_status}，请求被风控拦截，请稍后重试或更换网络",
            http_status,
        )

    if http_status != 200:
        return BilibiliCookieCheckResult(False, STATUS_ERROR, f"B站接口返回异常状态码 {http_status}", http_status)

    try:
        payload = json.loads(body)
    except ValueError:
        return BilibiliCookieCheckResult(False, STATUS_ERROR, "B站返回了非 JSON 响应", http_status)

    code = payload.get("code")
    data = payload.get("data") or {}
    if code == 0 and data.get("isLogin"):
        nickname = str(data.get("uname") or "")
        mid = str(data.get("mid") or "")
        message = f"Cookie 有效，登录态正常（{nickname}）" if nickname else "Cookie 有效，登录态正常"
        return BilibiliCookieCheckResult(True, STATUS_VALID, message, http_status, mid=mid, nickname=nickname)

    if code == -101 or data.get("isLogin") is False:
        return BilibiliCookieCheckResult(
            False,
            STATUS_EXPIRED,
            "Cookie 已失效（登录态丢失），请在浏览器重新登录 B站后重新导入 Cookie",
            http_status,
        )

    detail = payload.get("message") or f"code={code}"
    return BilibiliCookieCheckResult(False, STATUS_ERROR, f"B站返回异常状态：{detail}", http_status)


def check_bilibili_cookie(
    cookie: str,
    *,
    timeout: float = 8.0,
    proxy: str | None = None,
    use_cache: bool = True,
) -> BilibiliCookieCheckResult:
    """检查一份 B站 Cookie 是否仍处于登录态。

    网络异常时返回 ``STATUS_ERROR``，调用方应保持原有 Cookie（fail-open），
    避免因为自检请求本身失败而影响正常下载。
    """
    cookie = (cookie or "").strip()
    if not cookie:
        return BilibiliCookieCheckResult(False, STATUS_MISSING, "未提供 Cookie")

    missing = inspect_cookie_structure(cookie)
    if missing:
        return BilibiliCookieCheckResult(
            False,
            STATUS_EXPIRED,
            f"Cookie 缺少登录态字段（{'/'.join(missing)}），请重新获取",
        )

    # None = 跟随系统代理，"" = 强制直连；两者网络路径不同，缓存必须区分。
    proxy_key = "<inherit>" if proxy is None else proxy
    cache_key = hashlib.sha256(f"{proxy_key}|{cookie}".encode()).hexdigest()
    now = time.monotonic()
    if use_cache:
        cached = _cache.get(cache_key)
        if cached and now - cached[0] < _CACHE_TTL_SECONDS:
            return cached[1]

    request = urllib.request.Request(
        NAV_ENDPOINT,
        headers={
            "User-Agent": _USER_AGENT,
            "Referer": "https://www.bilibili.com/",
            "Cookie": cookie,
        },
    )

    try:
        with _build_opener(proxy).open(request, timeout=timeout) as response:
            http_status = int(response.status)
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        http_status = int(exc.code)
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # pragma: no cover - 读取错误响应体失败
            body = ""
        result = _interpret_response(http_status, body)
        if result.status in (STATUS_EXPIRED, STATUS_BLOCKED):
            _cache[cache_key] = (now, result)
        return result
    except Exception as exc:  # noqa: BLE001 - 网络异常 fail-open
        logger.debug("B站 Cookie 自检请求失败: %s", exc)
        return BilibiliCookieCheckResult(False, STATUS_ERROR, f"自检请求失败：{exc}")

    result = _interpret_response(http_status, body)
    if result.status in (STATUS_VALID, STATUS_EXPIRED):
        _cache[cache_key] = (now, result)
    return result


def clear_cookie_check_cache() -> None:
    """清空自检缓存（测试或重新导入 Cookie 后使用）。"""
    _cache.clear()
