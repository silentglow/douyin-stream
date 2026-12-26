from __future__ import annotations

"""抖音元数据网关：仅用 F2 的签名与请求模型，自行控制 httpx、游标、页间隔与停止条件。"""

import asyncio
import datetime as dt
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx
from f2.apps.douyin.api import DouyinAPIEndpoints
from f2.apps.douyin.model import PostDetail, UserPost, UserProfile
from f2.apps.douyin.utils import ABogusManager, ClientConfManager, XBogusManager

from media_tools.douyin.core.cancel_registry import is_task_cancelled
from media_tools.logger import get_logger

logger = get_logger("native.gateway")

VIDEO_AWEME_TYPES = frozenset({0, 4, 55, 61, 109, 201, 150})
LIVE_PHOTO_AWEME_TYPE = 68
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

PageFetcher = Callable[[str], Awaitable[dict[str, Any]]]


def safe_resolve_headers(url: str) -> dict[str, str] | None:
    """非抖音域名的跳转解析禁止携带 Cookie，防止会话凭据外泄。"""
    host = (urlsplit(url).hostname or "").lower()
    if host == "douyin.com" or host.endswith(".douyin.com") or host.endswith(".iesdouyin.com"):
        return None
    return {"Cookie": ""}


class TaskCancelledError(Exception):
    """内部协作取消信号（仅在检测到任务取消事件时抛出，最终由编排层统一转 CancelledError）。"""


class GatewayFetchError(RuntimeError):
    """元数据网关请求失败，附带 HTTP 状态码与业务 status_code 便于错误分类与 Cookie 轮换。"""

    def __init__(
        self,
        message: str,
        *,
        http_status: int = 0,
        api_status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.api_status_code = api_status_code


@dataclass
class NativeAweme:
    aweme_id: str
    desc: str
    create_time: int  # 秒
    duration_ms: int
    aweme_type: int
    play_urls: list[str]
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class FetchUserPostResult:
    items: list[NativeAweme] = field(default_factory=list)
    uid: str = ""
    sec_user_id: str = ""
    nickname: str = ""
    pages_fetched: int = 0
    raw_item_count: int = 0  # 时间区间内见过的原始去重作品数（含被类型/公开性过滤的项，用于完整性检测）
    list_complete: bool = False  # 自然翻到末页或到达时间下界（未被 max_counts 截断、未报错）
    hit_max_counts: bool = False
    fetch_error: str = ""


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def parse_interval_ms(interval: str | None) -> tuple[int, int]:
    """解析 'YYYY-MM-DD|YYYY-MM-DD' 为东八区毫秒区间 [start_ms, end_ms]，无区间返回 (0, 0)。"""
    text = (interval or "").strip()
    if not text or text.lower() in ("all", "none"):
        return 0, 0
    parts = text.split("|")
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        return 0, 0
    try:
        start_d = dt.datetime.strptime(parts[0].strip(), "%Y-%m-%d")
        end_d = dt.datetime.strptime(parts[1].strip(), "%Y-%m-%d")
    except ValueError:
        return 0, 0
    start_dt = start_d.replace(tzinfo=_SHANGHAI_TZ)
    end_dt = end_d.replace(hour=23, minute=59, second=59, tzinfo=_SHANGHAI_TZ)
    return int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)


def _clean_url_list(urls: Any) -> list[str]:
    out: list[str] = []
    if isinstance(urls, list):
        for u in urls:
            s = str(u or "").strip()
            if s.startswith("http") and s not in out:
                out.append(s)
    return out


def extract_play_urls(aweme: dict[str, Any]) -> list[str]:
    """提取候选播放地址（按码率与兜底地址优先级去重保序，供断流/403 failover）。"""
    aweme_type = _to_int(aweme.get("aweme_type"), 0)
    candidates: list[str] = []

    def _add(urls: list[str]) -> None:
        for u in urls:
            if u not in candidates:
                candidates.append(u)

    if aweme_type == LIVE_PHOTO_AWEME_TYPE:
        for img in aweme.get("images") or []:
            if isinstance(img, dict):
                live_video = img.get("video") or {}
                pa = (live_video or {}).get("play_addr") or {}
                _add(_clean_url_list(pa.get("url_list")))
        if candidates:
            return candidates

    video = aweme.get("video") or {}
    if not isinstance(video, dict):
        return candidates
    for br in video.get("bit_rate") or []:
        if isinstance(br, dict):
            pa = br.get("play_addr") or {}
            _add(_clean_url_list(pa.get("url_list")))
    pa = video.get("play_addr") or {}
    _add(_clean_url_list(pa.get("url_list")))
    dl = video.get("download_addr") or {}
    _add(_clean_url_list(dl.get("url_list")))
    return candidates


def is_supported_public_video(aweme: dict[str, Any]) -> bool:
    if not str(aweme.get("aweme_id") or "").strip():
        return False
    status = aweme.get("status") or {}
    if isinstance(status, dict):
        if status.get("is_prohibited") is True:
            return False
        private_status = status.get("private_status")
        if private_status is not None and _to_int(private_status, 0) not in (0, 1, 2):
            return False
    aweme_type = _to_int(aweme.get("aweme_type"), 0)
    if aweme_type == LIVE_PHOTO_AWEME_TYPE:
        return bool(extract_play_urls(aweme))
    if aweme_type not in VIDEO_AWEME_TYPES:
        return False
    video = aweme.get("video")
    return isinstance(video, dict)


def normalize_aweme(raw: dict[str, Any]) -> NativeAweme:
    video = raw.get("video") or {}
    duration_ms = _to_int(video.get("duration"), 0) if isinstance(video, dict) else 0
    return NativeAweme(
        aweme_id=str(raw.get("aweme_id") or "").strip(),
        desc=str(raw.get("desc") or ""),
        create_time=_to_int(raw.get("create_time"), 0),
        duration_ms=duration_ms,
        aweme_type=_to_int(raw.get("aweme_type"), 0),
        play_urls=extract_play_urls(raw),
        raw=raw,
    )


class DouyinMetadataGateway:
    """基于自有 httpx.AsyncClient 的轻量元数据网关（不走 F2 get_fetch_data 的 20s 空响应重试）。"""

    def __init__(
        self,
        kwargs: dict[str, Any] | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        api_base_url: str | None = None,
        page_size: int = 20,
        page_interval: float = 1.0,
        page_fetcher: PageFetcher | None = None,
    ) -> None:
        self._kwargs = dict(kwargs or {})
        self._cookie = str(self._kwargs.get("cookie") or "")
        headers = dict(self._kwargs.get("headers") or {})
        headers.setdefault("User-Agent", _DEFAULT_UA)
        headers.setdefault("Referer", "https://www.douyin.com/")
        self._headers = headers
        self._ua = headers.get("User-Agent") or _DEFAULT_UA
        self._page_size = max(1, int(page_size))
        self._page_interval = max(0.0, float(page_interval))
        self._api_base_url = (api_base_url or "").strip().rstrip("/")
        self._external_client = client is not None
        self._client: httpx.AsyncClient | None = client
        self._page_fetcher = page_fetcher
        encryption = ClientConfManager.encryption()
        self._bogus = ABogusManager if encryption == "ab" else XBogusManager

    async def __aenter__(self) -> DouyinMetadataGateway:
        if self._client is None:
            cookie_value = self._cookie
            hdrs = {**self._headers}
            if cookie_value:
                hdrs["Cookie"] = cookie_value
            self._client = httpx.AsyncClient(
                headers=hdrs,
                timeout=httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0),
                follow_redirects=True,
            )
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._client is not None and not self._external_client:
            await self._client.aclose()
            self._client = None

    def set_cookie(self, cookie: str) -> None:
        """运行时切换 Cookie 并同步更新网关与底层 httpx 客户端的设备指纹头。"""
        from media_tools.douyin.core.cookie_check import parse_cookie_keys

        self._cookie = cookie
        for hdrs in (self._headers, self._client.headers if self._client is not None else None):
            if hdrs is None:
                continue
            for key in list(hdrs.keys()):
                if key.lower() in ("cookie", "uifid", "x-tt-argus"):
                    del hdrs[key]
            hdrs["Cookie"] = cookie
            uifid = parse_cookie_keys(cookie).get("uifid")
            if uifid:
                hdrs["uifid"] = uifid
                hdrs["x-tt-argus"] = "1"

    def build_endpoint(self, path_or_full_url: str, params_model: Any) -> str:
        endpoint = self._bogus.model_2_endpoint(self._ua, path_or_full_url, params_model.model_dump())
        if self._api_base_url:
            parts = urlsplit(endpoint)
            base_parts = urlsplit(self._api_base_url)
            endpoint = urlunsplit((base_parts.scheme, base_parts.netloc, parts.path, parts.query, parts.fragment))
        return endpoint

    async def _get_json(self, endpoint: str, *, task_id: str | None = None) -> dict[str, Any]:
        _raise_if_cancelled(task_id)
        if self._page_fetcher is not None:
            data = await self._page_fetcher(endpoint)
        else:
            if self._client is None:
                await self.__aenter__()
            assert self._client is not None
            resp = await self._client.get(endpoint)
            if resp.status_code != 200:
                raise GatewayFetchError(f"元数据接口 HTTP {resp.status_code}", http_status=resp.status_code)
            data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError("元数据接口返回非 JSON 对象")
        status_code = data.get("status_code")
        if status_code is not None and _to_int(status_code, -1) != 0:
            status_msg = data.get("status_msg") or ""
            raise GatewayFetchError(
                f"元数据接口 status_code={status_code} {status_msg}".strip(),
                http_status=200,
                api_status_code=_to_int(status_code, -1),
            )
        _raise_if_cancelled(task_id)
        return data

    async def fetch_user_post_page(
        self,
        sec_user_id: str,
        *,
        cursor_ms: int = 0,
        count: int | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """抓取单页作品列表（游标与重试策略由调用方控制，供边下边转流水线使用）。"""
        params = UserPost(max_cursor=int(cursor_ms), count=int(count or self._page_size), sec_user_id=sec_user_id)
        endpoint = self.build_endpoint(DouyinAPIEndpoints.USER_POST, params)
        return await self._get_json(endpoint, task_id=task_id)

    async def fetch_user_post_pages(
        self,
        sec_user_id: str,
        *,
        interval: str | None = None,
        max_counts: int | None = None,
        task_id: str | None = None,
    ) -> FetchUserPostResult:
        """按正确游标翻页获取博主作品，到目标时间范围下界即停，绝不 yield/收录越界页内容。"""
        result = FetchUserPostResult(sec_user_id=sec_user_id)
        if not sec_user_id:
            result.fetch_error = "sec_user_id 为空"
            return result

        start_ms, end_ms = parse_interval_ms(interval)
        cur_cursor = end_ms if end_ms > 0 else 0
        seen_cursors: set[int] = {cur_cursor}
        seen_ids: set[str] = set()
        seen_raw_ids: set[str] = set()
        pages = 0

        while True:
            _raise_if_cancelled(task_id)
            if pages > 0 and self._page_interval > 0:
                # 独立页间隔（默认 1s），绝不使用 >=20s 的下载超时作为页间隔
                await _sleep_cancel_aware(self._page_interval, task_id)

            remaining = None
            if max_counts and int(max_counts) > 0:
                remaining = max(0, int(max_counts) - len(result.items))
                if remaining <= 0:
                    result.hit_max_counts = True
                    result.list_complete = False
                    break
            count = self._page_size if remaining is None else min(self._page_size, remaining)
            params = UserPost(max_cursor=int(cur_cursor), count=int(count), sec_user_id=sec_user_id)
            endpoint = self.build_endpoint(DouyinAPIEndpoints.USER_POST, params)

            pages += 1
            try:
                data = await self._get_json(endpoint, task_id=task_id)
            except TaskCancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 抓取错误必须显式记录到 fetch_error，不静默当空列表
                result.pages_fetched = pages
                result.fetch_error = str(exc) or type(exc).__name__
                result.list_complete = False
                logger.warning("native 抓取作品列表失败 sec_user_id=%s: %s", sec_user_id[:24], result.fetch_error)
                return result

            result.pages_fetched = pages
            raw_list = data.get("aweme_list")
            aweme_list = [a for a in raw_list if isinstance(a, dict)] if isinstance(raw_list, list) else []
            has_more = bool(_to_int(data.get("has_more"), 0))

            # 提取作者元信息（优先首条带 author 的记录）
            for a in aweme_list:
                author = a.get("author") or {}
                if isinstance(author, dict):
                    if not result.uid and author.get("uid"):
                        result.uid = str(author.get("uid"))
                    if not result.nickname and author.get("nickname"):
                        result.nickname = str(author.get("nickname"))

            reached_before_start = False
            for a in aweme_list:
                create_time_sec = _to_int(a.get("create_time"), 0)
                create_ms = create_time_sec * 1000
                if start_ms > 0 and create_time_sec > 0 and create_ms < start_ms:
                    # 列表按时间倒序：一旦早于下界即到达目标范围边界，停止本页后续更旧作品与翻页
                    reached_before_start = True
                    break
                if end_ms > 0 and create_time_sec > 0 and create_ms > end_ms:
                    continue
                raw_aid = str(a.get("aweme_id") or "").strip()
                if raw_aid and raw_aid not in seen_raw_ids:
                    seen_raw_ids.add(raw_aid)
                    result.raw_item_count += 1
                if not is_supported_public_video(a):
                    continue
                aid = str(a.get("aweme_id") or "").strip()
                if not aid or aid in seen_ids:
                    continue
                seen_ids.add(aid)
                result.items.append(normalize_aweme(a))
                if max_counts and int(max_counts) > 0 and len(result.items) >= int(max_counts):
                    break

            if max_counts and int(max_counts) > 0 and len(result.items) >= int(max_counts):
                result.hit_max_counts = True
                result.list_complete = False
                break

            if reached_before_start:
                result.list_complete = True
                break

            if not has_more:
                result.list_complete = True
                break

            # has_more=1 但本页原始为空：抖音偶发空页时防御性停止，避免死循环
            if not aweme_list:
                result.list_complete = False
                break

            next_cursor = _to_int(data.get("max_cursor"), 0)
            if next_cursor <= 0:
                result.list_complete = False
                break
            if next_cursor in seen_cursors:
                # 游标未推进，防死循环
                result.list_complete = False
                break
            if start_ms > 0 and next_cursor < start_ms:
                # 下一页游标已早于时间下界
                result.list_complete = True
                break

            seen_cursors.add(next_cursor)
            cur_cursor = next_cursor

        return result

    async def fetch_aweme_detail(self, aweme_id: str, *, task_id: str | None = None) -> dict[str, Any] | None:
        if not aweme_id:
            return None
        endpoint = self.build_endpoint(DouyinAPIEndpoints.POST_DETAIL, PostDetail(aweme_id=aweme_id))
        data = await self._get_json(endpoint, task_id=task_id)
        detail = data.get("aweme_detail")
        if not isinstance(detail, dict) or not detail.get("aweme_id"):
            return None
        return detail

    async def fetch_user_profile(self, sec_user_id: str, *, task_id: str | None = None) -> dict[str, Any] | None:
        if not sec_user_id:
            return None
        endpoint = self.build_endpoint(DouyinAPIEndpoints.USER_DETAIL, UserProfile(sec_user_id=sec_user_id))
        data = await self._get_json(endpoint, task_id=task_id)
        user = data.get("user")
        return user if isinstance(user, dict) else None

    async def resolve_sec_user_id(self, url: str, *, task_id: str | None = None) -> str:
        text = (url or "").strip()
        m = re.search(r"user/([^/?#\s]+)", text)
        if m and m.group(1) and m.group(1).lower() not in ("self", "me"):
            return m.group(1)
        _raise_if_cancelled(task_id)
        if self._client is None:
            await self.__aenter__()
        assert self._client is not None
        resp = await self._client.get(text, headers=safe_resolve_headers(text))
        _raise_if_cancelled(task_id)
        final_url = str(resp.url)
        sec = _extract_sec_uid_from_url(final_url) or _extract_sec_uid_from_query(resp.text[:50000])
        if not sec:
            m2 = re.search(r"user/([^/?#\s]+)", final_url)
            if m2:
                sec = m2.group(1)
        return sec

    async def resolve_aweme_id(self, url: str, *, task_id: str | None = None) -> str:
        text = (url or "").strip()
        m = re.search(r"(?:video|note)/(\d+)", text)
        if m:
            return m.group(1)
        _raise_if_cancelled(task_id)
        if self._client is None:
            await self.__aenter__()
        assert self._client is not None
        resp = await self._client.get(text, headers=safe_resolve_headers(text))
        _raise_if_cancelled(task_id)
        final_url = str(resp.url)
        m2 = re.search(r"(?:video|note)/(\d+)", final_url)
        if m2:
            return m2.group(1)
        qs = parse_qs(urlsplit(final_url).query)
        for key in ("aweme_id", "group_id", "item_id"):
            vals = qs.get(key)
            if vals and str(vals[0]).isdigit():
                return str(vals[0])
        return ""


def _extract_sec_uid_from_url(url: str) -> str:
    m = re.search(r"sec_uid=([^&#\s]+)", url or "")
    return m.group(1) if m else ""


def _extract_sec_uid_from_query(html: str) -> str:
    if not html:
        return ""
    m = re.search(r"sec_uid=([^&\"'\\]+)", html)
    return m.group(1) if m else ""


def _raise_if_cancelled(task_id: str | None) -> None:
    if is_task_cancelled(task_id):
        raise TaskCancelledError(f"任务 {task_id} 已取消")


async def _sleep_cancel_aware(seconds: float, task_id: str | None) -> None:
    if seconds <= 0:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while True:
        _raise_if_cancelled(task_id)
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, 0.2))
