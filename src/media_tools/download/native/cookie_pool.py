from __future__ import annotations

"""抖音 Cookie 池会话：持有当前 Cookie、共享 httpx 客户端与元数据网关，支持失败自动轮换。

严格防误标：只有自检结果明确为 ``expired`` 时才把账号在 ``Accounts_Pool`` 标为 expired；
``blocked``（风控拦截）与 ``error``（网络/接口异常）仅在本轮切换避开，不改库状态。
"""

import os
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import httpx

from media_tools.douyin.core.cookie_check import check_douyin_cookie, parse_cookie_keys
from media_tools.download.native.gateway import DouyinMetadataGateway
from media_tools.logger import get_logger

logger = get_logger("native.cookie_pool")

CONFIG_COOKIE_KEY = "__config__"


class AllDouyinCookiesUnavailableError(RuntimeError):
    """所有候选抖音 Cookie 均不可用（过期或被风控），需要用户更新 Cookie。"""


def headers_for_cookie(base_headers: dict[str, str] | None, cookie: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in (base_headers or {}).items():
        if k.lower() in ("cookie", "uifid", "x-tt-argus"):
            continue
        out[k] = v
    out["Cookie"] = cookie
    uifid = parse_cookie_keys(cookie).get("uifid")
    if uifid:
        out["uifid"] = uifid
        out["x-tt-argus"] = "1"
    return out


def is_auth_related_error(exc_or_msg: Any, http_status: int = 0, api_status_code: int | None = None) -> bool:
    text = str(exc_or_msg or "")
    hs = http_status or int(getattr(exc_or_msg, "http_status", 0) or 0)
    code = api_status_code if api_status_code is not None else getattr(exc_or_msg, "api_status_code", None)
    if hs in (401, 403) or code == 8:
        return True
    lowered = text.lower()
    markers = (
        "http 401",
        "http 403",
        "status_code=8",
        "未登录",
        "登录态",
        "argus",
        "cookie",
        "风控",
        "uifid",
    )
    return any(m in lowered for m in markers)


class DouyinCookiePoolSession:
    def __init__(
        self,
        *,
        page_size: int = 20,
        page_interval: float = 1.0,
        checker: Callable[..., Awaitable[Any]] | None = None,
        account_lister: Callable[[], list[Any]] | None = None,
        status_marker: Callable[[str, str], Any] | None = None,
        usage_marker: Callable[[str], Any] | None = None,
        client_factory: Callable[[dict[str, str]], httpx.AsyncClient] | None = None,
        base_headers: dict[str, str] | None = None,
        config_cookie: str | None = None,
    ) -> None:
        self._page_size = page_size
        self._page_interval = page_interval
        self._checker = checker or check_douyin_cookie
        self._account_lister = account_lister
        self._status_marker = status_marker
        self._usage_marker = usage_marker
        self._client_factory = client_factory
        self._override_base_headers = base_headers
        self._override_config_cookie = config_cookie

        self.base_headers: dict[str, str] = {}
        self.config_cookie: str = ""
        self.current_account_id: str = ""
        self.current_cookie: str = ""
        self.current_key: str = ""
        self.tried_ids: set[str] = set()
        self.tried_cookie_values: set[str] = set()
        self.headers: dict[str, str] = {}
        self.client: httpx.AsyncClient | None = None
        self.gateway: DouyinMetadataGateway | None = None
        self._closed = False

    def _list_pool_accounts(self) -> list[Any]:
        if self._account_lister is not None:
            return list(self._account_lister() or [])
        from media_tools.core.cookie_manager import get_cookie_manager

        return get_cookie_manager().list_accounts("douyin")

    def _mark_status(self, account_id: str, status: str) -> None:
        if not account_id:
            return
        try:
            if self._status_marker is not None:
                self._status_marker(account_id, status)
            else:
                from media_tools.core.cookie_manager import get_cookie_manager

                get_cookie_manager().mark_account_status("douyin", account_id, status)
        except Exception as exc:  # noqa: BLE001 - 状态回写失败不阻塞切换到下一个 Cookie
            logger.warning("标记抖音 Cookie 状态失败 account_id=%s status=%s: %s", account_id, status, exc)

    def _mark_used(self, account_id: str) -> None:
        if not account_id:
            return
        try:
            if self._usage_marker is not None:
                self._usage_marker(account_id)
            else:
                from media_tools.core.cookie_manager import get_cookie_manager

                get_cookie_manager().mark_account_used("douyin", account_id)
        except Exception as exc:  # noqa: BLE001 - 使用时间更新失败不影响主流程
            logger.debug("标记抖音 Cookie 使用时间失败: %s", exc)

    def _default_candidates(self, include_config: bool = True) -> list[tuple[str, str, str]]:
        try:
            accounts = self._list_pool_accounts()
        except Exception as exc:  # noqa: BLE001 - 池查询失败时仍允许回退 config cookie
            logger.warning("读取抖音 Cookie 池失败: %s", exc)
            accounts = []
        out: list[tuple[str, str, str]] = []
        seen_keys: set[str] = set()
        active = [a for a in accounts if getattr(a, "status", "") == "active" and getattr(a, "cookie_data", "")]
        # 标准 LRU：从未使用过（last_used 为空）的优先，其次最久未使用的优先
        def _lru_key(a: Any) -> tuple[int, datetime, str]:
            raw = str(getattr(a, "last_used", "") or "").strip()
            if not raw:
                return (0, datetime.min, "")
            try:
                dt = datetime.fromisoformat(raw)
                if dt.tzinfo is not None:
                    dt = dt.astimezone().replace(tzinfo=None)
            except ValueError:
                return (1, datetime.min, raw)
            return (1, dt, raw)

        active.sort(key=_lru_key)
        for a in active:
            aid = str(getattr(a, "account_id", "") or "")
            cookie = str(getattr(a, "cookie_data", "") or "").strip()
            if aid and cookie and aid not in seen_keys:
                seen_keys.add(aid)
                out.append((aid, cookie, aid))
        if include_config and self.config_cookie:
            ck = CONFIG_COOKIE_KEY
            if ck not in seen_keys:
                out.append(("", self.config_cookie, ck))
        return out

    async def start(self) -> None:
        if self._override_base_headers is not None:
            self.base_headers = dict(self._override_base_headers)
        else:
            self.base_headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                ),
                "Referer": "https://www.douyin.com/",
                "Accept": "*/*",
            }
            try:
                from media_tools.douyin.core.f2_helper import get_f2_kwargs

                kwargs = get_f2_kwargs(mark_used=False) or {}
                for k, v in (kwargs.get("headers") or {}).items():
                    if k and v and str(k).lower() not in ("cookie", "uifid", "x-tt-argus"):
                        self.base_headers[str(k)] = str(v)
            except Exception as exc:  # noqa: BLE001 - F2 配置不可用时用默认 UA 兜底
                logger.debug("读取 F2 headers 失败: %s", exc)

        if self._override_config_cookie is not None:
            self.config_cookie = self._override_config_cookie
        else:
            try:
                from media_tools.douyin.core.config_mgr import get_config

                self.config_cookie = str(get_config().get_cookie() or "")
            except Exception:  # noqa: BLE001 - 配置主 Cookie 读取失败可忽略
                self.config_cookie = ""

        candidates = self._default_candidates(include_config=True)
        if not candidates:
            raise AllDouyinCookiesUnavailableError("抖音 Cookie 池与全局配置均为空，请先在设置页配置 Cookie")
        account_id, cookie, key = candidates[0]
        self.tried_ids = {key}
        self.tried_cookie_values = {cookie}
        self.apply_cookie(account_id, cookie, key)
        self._mark_used(account_id)

    def apply_cookie(self, account_id: str, cookie: str, key: str) -> None:
        self.current_account_id = account_id
        self.current_cookie = cookie
        self.current_key = key
        self.headers = headers_for_cookie(self.base_headers, cookie)

        if self.client is None:
            if self._client_factory is not None:
                self.client = self._client_factory(dict(self.headers))
            else:
                self.client = httpx.AsyncClient(
                    headers=dict(self.headers),
                    timeout=httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0),
                    follow_redirects=True,
                )
        else:
            for existing in list(self.client.headers.keys()):
                if existing.lower() in ("cookie", "uifid", "x-tt-argus"):
                    del self.client.headers[existing]
            for k, v in self.headers.items():
                self.client.headers[k] = v

        api_base = (os.environ.get("MEDIA_TOOLS_NATIVE_API_BASE_URL") or "").strip() or None
        if self.gateway is None:
            self.gateway = DouyinMetadataGateway(
                kwargs={"headers": self.headers, "cookie": cookie},
                client=self.client,
                api_base_url=api_base,
                page_size=self._page_size,
                page_interval=self._page_interval,
            )
        else:
            self.gateway.set_cookie(cookie)

    async def _run_checker(self, cookie: str) -> Any:
        try:
            return await self._checker(cookie, timeout=10.0)
        except TypeError:
            return await self._checker(cookie)

    async def handle_auth_failure(
        self,
        exc_or_msg: Any,
        *,
        http_status: int = 0,
        api_status_code: int | None = None,
    ) -> bool:
        """处理一次疑似 Cookie/风控失败。

        - 非 Cookie/风控类错误返回 ``False``（调用方按普通网络重试处理）；
        - 自检确认 ``expired`` 时把当前池账号标为 ``expired``（``blocked``/``error`` 绝不标 expired）；
        - 成功切到下一个未尝试过的 Cookie 返回 ``True``；
        - 候选池耗尽时抛出 ``AllDouyinCookiesUnavailableError``。
        """
        if not is_auth_related_error(exc_or_msg, http_status=http_status, api_status_code=api_status_code):
            return False

        cur_account = self.current_account_id
        cur_key = self.current_key or CONFIG_COOKIE_KEY
        cur_cookie = self.current_cookie

        if cur_cookie:
            res = await self._run_checker(cur_cookie)
            status = getattr(res, "status", "error")
            if status == "expired" and cur_account:
                self._mark_status(cur_account, "expired")
                logger.info("抖音 Cookie 自检确认过期，已标记账号失效: %s", cur_account[:8])
            elif status == "expired":
                logger.warning("当前配置主 Cookie 自检已过期（非账号池记录）")

        self.tried_ids.add(cur_key)
        if cur_cookie:
            self.tried_cookie_values.add(cur_cookie)

        for account_id, cookie, key in self._default_candidates(include_config=True):
            if key in self.tried_ids or cookie in self.tried_cookie_values:
                continue
            self.tried_ids.add(key)
            self.tried_cookie_values.add(cookie)
            self.apply_cookie(account_id, cookie, key)
            self._mark_used(account_id)
            logger.info("已自动切换到下一个抖音 Cookie（account_id=%s）", (account_id or "config")[:8])
            return True

        raise AllDouyinCookiesUnavailableError("所有抖音 Cookie 已失效或不可用，等待更新 Cookie")

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.client is not None:
            await self.client.aclose()
        self.client = None
