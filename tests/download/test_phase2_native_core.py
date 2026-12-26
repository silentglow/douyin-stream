from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
import pytest

from media_tools.core import background
from media_tools.core import config as core_config
from media_tools.douyin.core.cancel_registry import clear_cancel_event, set_cancel_event
from media_tools.download.native import singleflight
from media_tools.download.native.gateway import DouyinMetadataGateway, parse_interval_ms
from media_tools.download.native.service import (
    native_download_aweme,
    native_download_by_url,
    native_download_user,
)
from media_tools.scheduler import ledger, ops
from media_tools.scheduler.state import clear_task_pause_request, request_task_pause
from media_tools.store import db as store_db

TZ = ZoneInfo("Asia/Shanghai")
UID = "700000000000000001"
SEC_UID = "MS4wLjABAAAA_test_sec_uid_001"
NICK = "测试博主"


def _ms(y: int, m: int, d: int, hour: int = 12) -> int:
    return int(datetime(y, m, d, hour, 0, tzinfo=TZ).timestamp() * 1000)


def _mp4_bytes(total: int = 65536, seed: bytes = b"\x00\x00\x00\x20ftypisom") -> bytes:
    assert len(seed) >= 12
    body = bytearray(seed.ljust(total, b"\x5a"))
    body.extend(b"mdat")
    return bytes(body[: max(total, len(seed))])


def _raw_aweme(
    aid: str,
    create_ms: int,
    *,
    url: str,
    desc: str | None = None,
    aweme_type: int = 0,
    status_extra: dict | None = None,
    with_video: bool = True,
) -> dict:
    item: dict = {
        "aweme_id": aid,
        "desc": desc or f"作品 {aid[-4:]}",
        "create_time": str(int(create_ms // 1000)),
        "aweme_type": aweme_type,
        "author": {"uid": UID, "nickname": NICK, "sec_uid": SEC_UID},
        "statistics": {"digg_count": 10},
    }
    if aweme_type == 68:
        item["images"] = [{"video": {"play_addr": {"url_list": [url]}}}]
    elif with_video:
        item["video"] = {
            "duration": 8000,
            "play_addr": {"url_list": [url]},
        }
    if status_extra is not None:
        item["status"] = status_extra
    return item


@pytest.fixture()
def native_env(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "test.db"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    prev_path = store_db.get_db_path()
    store_db.set_db_path(str(db_file))
    store_db.reset_db_cache()
    store_db.init_db(str(db_file))
    core_config._settings_cache.clear()
    monkeypatch.setattr(background, "_main_loop", None, raising=False)
    monkeypatch.setattr(
        "media_tools.douyin.core.config_mgr.ConfigManager.get_download_path",
        lambda self: dl_dir,
    )
    core_config._set_system_setting("download_engine", "native")
    singleflight.reset_singleflight_metrics()

    tids: list[str] = []

    def insert_task(task_id: str, task_type: str = "download") -> str:
        tids.append(task_id)
        conn = store_db.open_db_connection(str(db_file))
        try:
            now = datetime.now().isoformat()
            conn.execute(
                "INSERT INTO task_queue (task_id, task_type, payload, status, progress, create_time, update_time, revision) "
                "VALUES (?, ?, '{}', 'RUNNING', 0.05, ?, ?, 1)",
                (task_id, task_type, now, now),
            )
            conn.commit()
        finally:
            conn.close()
        return task_id

    def set_ledger(enabled: bool) -> None:
        core_config._set_system_setting("task_ledger_enabled", "true" if enabled else "false")
        core_config._settings_cache.clear()

    def query(sql: str, params: tuple = ()) -> list[dict]:
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def task_row(task_id: str) -> dict:
        rows = query("SELECT * FROM task_queue WHERE task_id = ?", (task_id,))
        assert rows
        return rows[0]

    def items(task_id: str) -> list[dict]:
        return query("SELECT * FROM task_items WHERE task_id = ? ORDER BY aweme_id", (task_id,))

    def set_creator_watermark(value: str | None = None) -> None:
        conn = store_db.open_db_connection(str(db_file))
        try:
            conn.execute(
                "INSERT OR REPLACE INTO creators (uid, sec_user_id, nickname, last_fetch_time) VALUES (?, ?, ?, ?)",
                (UID, SEC_UID, NICK, value),
            )
            conn.commit()
        finally:
            conn.close()

    yield SimpleNamespace(
        db_file=str(db_file),
        dl_dir=dl_dir,
        set_ledger=set_ledger,
        insert_task=insert_task,
        query=query,
        task_row=task_row,
        items=items,
        set_creator_watermark=set_creator_watermark,
    )

    for tid in tids:
        clear_cancel_event(tid)
        clear_task_pause_request(tid)
    store_db.close_db_connection()
    store_db.set_db_path(prev_path)
    store_db.reset_db_cache()
    core_config._settings_cache.clear()


def _assert_five_bucket_identity(items_rows: list[dict]) -> None:
    # 五桶（success/skipped/failed/running/pending）之和恒等于总条目数
    buckets = {"completed": 0, "skipped": 0, "failed": 0, "running": 0, "pending": 0}
    for r in items_rows:
        assert r["status"] in buckets, f"非法条目状态 {r['status']}"
        buckets[r["status"]] += 1
    assert sum(buckets.values()) == len(items_rows)


# ---------------------------------------------------------------------------
# 1. 对拍一致：游标、页间隔、时间下界停止、过滤规则
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gateway_parity_cursor_interval_and_stop(native_env, monkeypatch):
    start_ms, end_ms = parse_interval_ms("2026-03-10|2026-03-20")
    assert start_ms == _ms(2026, 3, 10, 0)
    assert end_ms == _ms(2026, 3, 20, 23) + 59 * 60 * 1000 + 59 * 1000

    v_ok = "https://cdn.example.com/v.mp4"
    # 第 1 页：2 个区间内正常视频 + 1 个图文 + 1 个私密 + 1 个晚于上界 + 1 个重复 ID
    page1 = {
        "status_code": 0,
        "has_more": 1,
        "max_cursor": _ms(2026, 3, 14, 0),
        "aweme_list": [
            _raw_aweme("7300000000000000101", _ms(2026, 3, 19), url=v_ok),
            _raw_aweme("7300000000000000102", _ms(2026, 3, 18), url=v_ok),
            _raw_aweme("7300000000000000103", _ms(2026, 3, 17), url="", aweme_type=150, with_video=False),
            _raw_aweme("7300000000000000104", _ms(2026, 3, 16), url=v_ok, status_extra={"private_status": 3}),
            _raw_aweme("7300000000000000105", _ms(2026, 3, 25), url=v_ok),  # 晚于上界跳过
            _raw_aweme("7300000000000000101", _ms(2026, 3, 19), url=v_ok),  # 重复跳过
        ],
    }
    # 第 2 页：1 个区间内、1 个刚好等于下界、随后 1 个早于下界（触发即停，后面再新也不收）
    page2 = {
        "status_code": 0,
        "has_more": 1,
        "max_cursor": _ms(2026, 3, 10, 0),
        "aweme_list": [
            _raw_aweme("7300000000000000201", _ms(2026, 3, 11), url=v_ok),
            _raw_aweme("7300000000000000202", start_ms, url=v_ok),
            _raw_aweme("7300000000000000203", start_ms - 60_000, url=v_ok),
            _raw_aweme("7300000000000000204", _ms(2026, 3, 12), url=v_ok),
        ],
    }
    # 第 3 页本不应被请求
    page3 = {
        "status_code": 0,
        "has_more": 0,
        "max_cursor": 0,
        "aweme_list": [_raw_aweme("7300000000000000301", _ms(2026, 3, 15), url=v_ok)],
    }

    requested: list[tuple[int, int]] = []

    async def fake_fetch(endpoint: str) -> dict:
        q = parse_qs(urlsplit(endpoint).query)
        mc = int(q["max_cursor"][0])
        cnt = int(q["count"][0])
        requested.append((mc, cnt))
        assert q["sec_user_id"][0] == SEC_UID
        assert "a_bogus" in q or "X-Bogus" in q
        if len(requested) == 1:
            assert mc == end_ms
            return page1
        if len(requested) == 2:
            assert mc == _ms(2026, 3, 14, 0)
            return page2
        return page3

    sleeps: list[tuple[float, str | None]] = []
    real_sleep = asyncio.sleep

    async def fake_cancel_sleep(sec: float, task_id_arg: str | None) -> None:
        sleeps.append((sec, task_id_arg))
        await real_sleep(0)

    monkeypatch.setattr("media_tools.download.native.gateway._sleep_cancel_aware", fake_cancel_sleep)

    gw = DouyinMetadataGateway(
        kwargs={"headers": {"User-Agent": "UA-test"}},
        page_interval=1.5,
        page_size=20,
        page_fetcher=fake_fetch,
    )
    res = await gw.fetch_user_post_pages(
        SEC_UID,
        interval="2026-03-10|2026-03-20",
        task_id="t-parity",
    )

    assert len(requested) == 2, "到下界即停，绝不请求第 3 页"
    assert all(cnt == 20 for _, cnt in requested)
    # 第 2 页前只睡一次独立 page_interval（1.5s），绝不睡 >=20s 超时
    assert sleeps == [(1.5, "t-parity")]

    expected_ids = {
        "7300000000000000101",
        "7300000000000000102",
        "7300000000000000201",
        "7300000000000000202",
    }
    assert {a.aweme_id for a in res.items} == expected_ids
    assert res.pages_fetched == 2
    assert res.list_complete is True
    assert res.fetch_error == ""
    # raw_item_count：页1 有 4 个去重原始 ID（105 晚于上界在累计前 continue）；
    # 页2 有 2 个（203 早于下界直接 break 不计入，204 在 break 后也不计）→ 共 6 个
    assert res.raw_item_count == 6

    # max_counts 截断：请求 count 必须收窄为剩余所需数量
    requested.clear()

    async def max_fetch(endpoint: str) -> dict:
        q = parse_qs(urlsplit(endpoint).query)
        requested.append((int(q["max_cursor"][0]), int(q["count"][0])))
        return page1

    gw2 = DouyinMetadataGateway(kwargs={}, page_interval=0.0, page_size=20, page_fetcher=max_fetch)
    res2 = await gw2.fetch_user_post_pages(SEC_UID, max_counts=1)
    assert len(requested) == 1 and requested[0][1] == 1
    assert res2.hit_max_counts is True
    assert [a.aweme_id for a in res2.items] == ["7300000000000000101"]


# ---------------------------------------------------------------------------
# 2. 断流/超时注入：绝不出现残次 mp4、绝不出现假 downloaded
# ---------------------------------------------------------------------------


def _make_mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"User-Agent": "UA-test", "Referer": "https://www.douyin.com/"},
        follow_redirects=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_enabled", [False, True])
async def test_fault_injection_never_lands_partial_or_fake_asset(native_env, ledger_enabled):
    native_env.set_ledger(ledger_enabled)
    task_id = native_env.insert_task("t-fault-ledger" if ledger_enabled else "t-fault-plain")
    native_env.set_creator_watermark("2026-03-01 00:00:00")

    good_mp4 = _mp4_bytes(32768)
    half = len(good_mp4) // 2
    urls = {
        "good": "https://cdn.example.com/good.mp4",
        "403": "https://cdn.example.com/err403.mp4",
        "html_ctype": "https://cdn.example.com/html_ctype.mp4",
        "html_body": "https://cdn.example.com/html_body.mp4",
        "half_len": "https://cdn.example.com/half_len.mp4",
        "drop": "https://cdn.example.com/drop.mp4",
        "timeout": "https://cdn.example.com/timeout.mp4",
        "flaky_fail": "https://cdn.example.com/flaky_fail.mp4",
        "flaky_ok": "https://cdn.example.com/flaky_ok.mp4",
    }
    counters: dict[str, int] = {k: 0 for k in urls}

    class AsyncSliceStream(httpx.AsyncByteStream):
        def __init__(self, data: bytes):
            self._data = data

        async def __aiter__(self):
            yield self._data

    class DropStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield good_mp4[:half]
            raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.lstrip("/")
        key = path.split(".")[0]
        counters[key] = counters.get(key, 0) + 1
        assert request.headers.get("Referer") == "https://www.douyin.com/"
        if key == "good":
            return httpx.Response(200, headers={"Content-Type": "video/mp4", "Content-Length": str(len(good_mp4))}, content=good_mp4)
        if key == "403":
            return httpx.Response(403, content=b"Forbidden")
        if key == "html_ctype":
            return httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<html>login</html>")
        if key == "html_body":
            return httpx.Response(200, headers={"Content-Type": "application/octet-stream"}, content=b"<!DOCTYPE html><html>verify</html>")
        if key == "half_len":
            return httpx.Response(
                200,
                headers={"Content-Type": "video/mp4", "Content-Length": str(len(good_mp4))},
                stream=AsyncSliceStream(good_mp4[:half]),
            )
        if key == "drop":
            return httpx.Response(200, headers={"Content-Type": "video/mp4"}, stream=DropStream())
        if key == "timeout":
            raise httpx.ReadTimeout("simulated read timeout", request=request)
        if key == "flaky_ok":
            if counters[key] == 1:
                return httpx.Response(403, content=b"Forbidden")
            return httpx.Response(200, headers={"Content-Type": "video/mp4"}, content=good_mp4)
        return httpx.Response(500, content=b"err")

    # 2 个作品：一个全部失败，一个首 URL 403 后 failover 到备选 URL 成功
    fail_aid = "7300000000000009001"
    ok_aid = "7300000000000009002"
    fail_urls = [urls["403"], urls["html_ctype"], urls["html_body"]]
    ok_urls = [urls["flaky_fail"], urls["flaky_ok"]]

    async def page_fetcher(endpoint: str) -> dict:
        path = urlsplit(endpoint).path
        if path.endswith("/profile/other/"):
            return {"status_code": 0, "user": {"uid": UID, "nickname": NICK, "aweme_count": 2}}
        return {
            "status_code": 0,
            "has_more": 0,
            "max_cursor": 0,
            "aweme_list": [
                _raw_aweme(fail_aid, _ms(2026, 3, 19), url=fail_urls[0], desc="必败作品"),
                _raw_aweme(ok_aid, _ms(2026, 3, 18), url=ok_urls[0], desc="failover成功"),
            ],
        }

    gw = DouyinMetadataGateway(kwargs={}, page_interval=0.0, page_fetcher=page_fetcher)
    client = _make_mock_client(handler)
    try:
        # 多 URL failover 单元测试：ok_urls 两个候选在单次下载内轮换
        from media_tools.download.native.stream import download_item_stream

        r_ok = await download_item_stream(
            client,
            aweme_id="failover_unit",
            title="t",
            candidate_urls=[urls["flaky_fail"], urls["flaky_ok"]],
            target_dir=native_env.dl_dir.parent / "unit_test_outside_downloads",
            filename="failover_unit_t.mp4",
            clean_title_fn=lambda s: s,
            max_attempts=3,
            retry_backoff=0.0,
            progress_interval=0.0,
        )
        assert r_ok.success is True
        assert counters["flaky_fail"] >= 1 and counters["flaky_ok"] >= 1

        # 让 fail_aid 只有坏 URL、ok_aid 只有好 URL 单独构造主页
        async def page_fetcher2(endpoint: str) -> dict:
            path = urlsplit(endpoint).path
            if path.endswith("/profile/other/"):
                return {"status_code": 0, "user": {"uid": UID, "nickname": NICK, "aweme_count": 4}}
            return {
                "status_code": 0,
                "has_more": 0,
                "max_cursor": 0,
                "aweme_list": [
                    _raw_aweme("7300000000000009101", _ms(2026, 3, 19), url=urls["half_len"], desc="半字节流"),
                    _raw_aweme("7300000000000009102", _ms(2026, 3, 18), url=urls["drop"], desc="中途断流"),
                    _raw_aweme("7300000000000009103", _ms(2026, 3, 17), url=urls["timeout"], desc="读超时"),
                    _raw_aweme("7300000000000009104", _ms(2026, 3, 16), url=urls["good"], desc="正常视频"),
                ],
            }

        del gw
        gw2 = DouyinMetadataGateway(kwargs={}, page_interval=0.0, page_fetcher=page_fetcher2)
        res = await native_download_user(
            f"https://www.douyin.com/user/{SEC_UID}",
            task_id=task_id,
            gateway=gw2,
            http_client=client,
            max_attempts=2,
            retry_backoff=0.0,
            progress_interval=0.01,
        )
    finally:
        await client.aclose()

    assert fail_aid  # 保留引用清晰
    assert ok_aid

    # 目录里只有正常视频 1 个 .mp4，且 0 个 .part
    all_files = list(native_env.dl_dir.rglob("*"))
    mp4s = [p for p in all_files if p.is_file() and p.suffix == ".mp4"]
    parts = [p for p in all_files if p.suffix == ".part"]
    assert len(mp4s) == 1
    assert mp4s[0].name.startswith("7300000000000009104_")
    assert parts == []

    # media_assets 只有正常视频是 downloaded
    assets = native_env.query("SELECT asset_id, video_status, video_path FROM media_assets WHERE video_status = 'downloaded'")
    assert {a["asset_id"] for a in assets} == {"7300000000000009104"}

    # video_metadata 只登记落盘成功项且 local_filename 正确
    meta = native_env.query("SELECT aweme_id, local_filename FROM video_metadata")
    assert len(meta) == 1
    assert meta[0]["aweme_id"] == "7300000000000009104"
    assert meta[0]["local_filename"] == mp4s[0].name

    # 水位绝不推进（存在失败 item）
    creator = native_env.query("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,))[0]
    assert creator["last_fetch_time"] == "2026-03-01 00:00:00"

    # 结果部分成功语义与 legacy 对齐
    assert res["success"] is True
    assert res["failed_count"] == 3
    assert res["partial"] is True

    if ledger_enabled:
        rows = native_env.items(task_id)
        by_id = {r["aweme_id"]: r for r in rows}
        assert by_id["7300000000000009104"]["status"] == "completed"
        assert by_id["7300000000000009104"]["attempts"] == 1
        for fid in ("7300000000000009101", "7300000000000009102", "7300000000000009103"):
            assert by_id[fid]["status"] == "failed"
            assert by_id[fid]["attempts"] == 2  # max_attempts=2，初始 1 + 失败 delta 1
            assert by_id[fid]["error_msg"]
        _assert_five_bucket_identity(rows)
        # 序列化五桶与 task_items 完全一致
        snap = ledger.serialize_task(native_env.task_row(task_id), rows)
        summary = json.loads(snap["payload"])["pipeline_progress"]["ledger"]
        assert summary["success"] == 1
        assert summary["failed"] == 3
        assert summary["running"] == 0
        assert summary["pending"] == 0
        assert summary["skipped"] == 0
    else:
        trow = native_env.task_row(task_id)
        assert trow["status"] == "RUNNING"  # native 内部只写 RUNNING 进度，终态交给 worker/调用方
        pp = json.loads(trow["payload"])["pipeline_progress"]
        assert pp["native"] is True


@pytest.mark.asyncio
async def test_retry_succeeds_on_second_attempt(native_env):
    good_mp4 = _mp4_bytes(32768)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadError("boom", request=request)
        return httpx.Response(200, headers={"Content-Type": "video/mp4"}, content=good_mp4)

    client = _make_mock_client(handler)
    aid = "7300000000000007777"
    try:
        from media_tools.download.native.stream import download_item_stream

        res = await download_item_stream(
            client,
            aweme_id=aid,
            title="重试成功",
            candidate_urls=["https://cdn.example.com/a.mp4"],
            target_dir=native_env.dl_dir / NICK,
            filename=f"{aid}_重试成功.mp4",
            clean_title_fn=lambda s: s,
            max_attempts=3,
            retry_backoff=0.0,
            progress_interval=0.0,
        )
        assert res.success is True and res.attempts == 2
        assert list((native_env.dl_dir / NICK).glob("*.part")) == []
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# 3. 取消测试：5 秒内停止（目标 <1.5s），之后绝无文件移动/水位更新/资产写入
# ---------------------------------------------------------------------------


class _DripStream(httpx.AsyncByteStream):
    """慢速滴漏流：先发数块，然后每 0.05s 发一块，模拟长时间下载中的网络流。"""

    def __init__(self, chunk: bytes, initial: int = 4):
        self._chunk = chunk
        self._initial = initial
        self.chunks_sent = 0

    async def __aiter__(self):
        for _ in range(self._initial):
            self.chunks_sent += 1
            yield self._chunk
        for _ in range(1000):
            await asyncio.sleep(0.05)
            self.chunks_sent += 1
            yield self._chunk


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_enabled", [False, True])
@pytest.mark.parametrize("cancel_mode", ["event", "task_cancel", "pause"])
async def test_cancel_stops_quickly_and_zero_side_effects_afterwards(native_env, ledger_enabled, cancel_mode):
    native_env.set_ledger(ledger_enabled)
    task_id = native_env.insert_task("t-cancel")
    native_env.set_creator_watermark("2026-02-01 00:00:00")
    chunk = b"\x00\x00\x00\x20ftypisom" + b"\x11" * (64 * 1024 - 12)

    drip = _DripStream(chunk)

    class SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"Content-Type": "video/mp4"}, stream=drip)

    client = httpx.AsyncClient(transport=SlowTransport(), headers={"User-Agent": "UA-test"})

    first_aid = "7300000000000003101"
    second_aid = "7300000000000003102"

    async def page_fetcher(endpoint: str) -> dict:
        if urlsplit(endpoint).path.endswith("/profile/other/"):
            return {"status_code": 0, "user": {"uid": UID, "nickname": NICK, "aweme_count": 2}}
        return {
            "status_code": 0,
            "has_more": 0,
            "max_cursor": 0,
            "aweme_list": [
                _raw_aweme(first_aid, _ms(2026, 3, 19), url=f"https://cdn.example.com/{first_aid}", desc="慢速1"),
                _raw_aweme(second_aid, _ms(2026, 3, 18), url=f"https://cdn.example.com/{second_aid}", desc="慢速2"),
            ],
        }

    gw = DouyinMetadataGateway(kwargs={}, page_interval=0.0, page_fetcher=page_fetcher)

    async def runner():
        await native_download_user(
            f"https://www.douyin.com/user/{SEC_UID}",
            task_id=task_id,
            gateway=gw,
            http_client=client,
            max_attempts=1,
            retry_backoff=0.0,
            progress_interval=0.01,
        )

    t = asyncio.create_task(runner())

    # 等第一个作品真正流式下载起来（已有 >= 3 块写入 .part）
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        parts = list(native_env.dl_dir.rglob("*.part"))
        if any(p.stat().st_size >= 3 * len(chunk) for p in parts) and drip.chunks_sent >= 4:
            break
        await asyncio.sleep(0.02)
    else:
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        await client.aclose()
        pytest.fail("下载未进入流式写盘阶段")

    t0 = time.monotonic()
    if cancel_mode == "event":
        set_cancel_event(task_id)
        t.cancel()  # 与线上 cancel 端点一致：先 set_cancel_event 再 active_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(t), timeout=5.0)
        await ops._mark_task_cancelled(task_id, "download")
    elif cancel_mode == "pause":
        request_task_pause(task_id)
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(t), timeout=5.0)
        await ops._mark_task_paused(task_id, "download")
    else:
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(t), timeout=5.0)
        await ops._mark_task_cancelled(task_id, "download")

    elapsed = time.monotonic() - t0
    assert t.done(), "任务必须在超时前彻底结束"
    assert elapsed < 5.0, f"取消耗时 {elapsed:.2f}s 超过 5s"
    assert elapsed < 1.5, f"取消耗时 {elapsed:.2f}s 过长（native 目标 1s 内）"

    # 取消落定时记录目录/水位/资产/元数据/条目快照
    def snapshot():
        files_now = {
            str(p.relative_to(native_env.dl_dir)): p.read_bytes()
            for p in native_env.dl_dir.rglob("*")
            if p.is_file()
        }
        assets_now = native_env.query("SELECT asset_id, video_status, update_time FROM media_assets ORDER BY asset_id")
        meta_now = native_env.query("SELECT aweme_id, local_filename FROM video_metadata ORDER BY aweme_id")
        creator_now = native_env.query("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,))[0]["last_fetch_time"]
        items_now = native_env.items(task_id) if ledger_enabled else []
        trow = native_env.task_row(task_id)
        return (
            files_now,
            assets_now,
            meta_now,
            creator_now,
            items_now,
            trow["status"],
            trow["progress"],
            trow["payload"],
            drip.chunks_sent,
        )

    snap1 = snapshot()
    assert all(not k.endswith(".part") for k in snap1[0]), f"取消后不得残留 .part: {list(snap1[0])}"
    assert snap1[5] in ("CANCELLED", "PAUSED")
    if cancel_mode != "pause":
        assert snap1[5] == "CANCELLED"
    if ledger_enabled:
        # 账本终态下 running 条目已归回 pending
        assert all(r["status"] != "running" for r in snap1[4])
    # 取消后未落盘完成的文件绝不进入 media_assets
    assert snap1[1] == [] and snap1[2] == []

    await asyncio.sleep(1.1)
    snap2 = snapshot()
    assert snap2 == snap1, "取消落定后发生文件/水位/资产/条目/网络流读取变化"
    await client.aclose()


@pytest.mark.asyncio
async def test_queued_task_cancelled_never_downloads(native_env):
    """排队等锁的任务在被取消后拿到锁也绝不下载。"""
    native_env.set_ledger(True)
    t1 = native_env.insert_task("t-q1")
    t2 = native_env.insert_task("t-q2")
    del t1, t2

    aid = "7300000000000008101"
    stream_requests = {"count": 0}
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class SlowStream(httpx.AsyncByteStream):
        def __init__(self, hold: bool):
            self._hold = hold

        async def __aiter__(self):
            head = b"\x00\x00\x00\x20ftypisom" + b"\x22" * (16384 - 12)
            yield head * 2
            if self._hold:
                first_started.set()
                await release_first.wait()
            else:
                await asyncio.sleep(0.05)
            yield head

    def handler(request: httpx.Request) -> httpx.Response:
        stream_requests["count"] += 1
        return httpx.Response(200, headers={"Content-Type": "video/mp4"}, stream=SlowStream(stream_requests["count"] == 1))

    async def page_fetcher(endpoint: str) -> dict:
        if urlsplit(endpoint).path.endswith("/profile/other/"):
            return {"status_code": 0, "user": {"uid": UID, "nickname": NICK, "aweme_count": 1}}
        return {
            "status_code": 0,
            "has_more": 0,
            "max_cursor": 0,
            "aweme_list": [_raw_aweme(aid, _ms(2026, 3, 19), url=f"https://cdn.example.com/{aid}", desc="单飞测试")],
        }

    client = _make_mock_client(handler)
    gw1 = DouyinMetadataGateway(kwargs={}, page_interval=0.0, page_fetcher=page_fetcher)
    gw2 = DouyinMetadataGateway(kwargs={}, page_interval=0.0, page_fetcher=page_fetcher)
    t_a = native_env.insert_task("t-queue-a")
    t_b = native_env.insert_task("t-queue-b")

    ta = asyncio.create_task(
        native_download_user(f"https://www.douyin.com/user/{SEC_UID}", task_id=t_a, gateway=gw1, http_client=client, min_video_bytes=100, progress_interval=0.01)
    )
    await asyncio.wait_for(first_started.wait(), timeout=3.0)

    tb = asyncio.create_task(
        native_download_user(f"https://www.douyin.com/user/{SEC_UID}", task_id=t_b, gateway=gw2, http_client=client, min_video_bytes=100, progress_interval=0.01)
    )
    # 等 t_b 进入排队状态
    await asyncio.sleep(0.15)
    assert stream_requests["count"] == 1, "排队任务绝不能在第一个持锁时并发请求媒体流"
    assert singleflight.get_singleflight_metrics()["queue_wait_total"] >= 1

    # 取消排队的 t_b
    set_cancel_event(t_b)
    await ops._mark_task_cancelled(t_b, "download")
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(tb, timeout=2.0)

    # 放行 t_a 完成
    release_first.set()
    res_a = await asyncio.wait_for(ta, timeout=5.0)
    assert res_a["success"] is True
    assert stream_requests["count"] == 1, "t_b 取消后不得发起任何媒体流请求"

    t_b_row = native_env.task_row(t_b)
    assert t_b_row["status"] == "CANCELLED"
    assert all(r["status"] == "pending" for r in native_env.items(t_b))

    clear_cancel_event(t_b)
    await client.aclose()


# ---------------------------------------------------------------------------
# 4. 并发测试：同一博主 2 个手动入口 + 1 个定时入口全局只有一个在执行
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_same_creator_singleflight(native_env):
    native_env.set_ledger(True)
    singleflight.reset_singleflight_metrics()
    aid1 = "7300000000000005101"
    aid2 = "7300000000000005102"
    good_mp4 = _mp4_bytes(32768)
    stream_in_flight = {"cur": 0, "max": 0, "total": 0}

    class TrackingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            stream_in_flight["cur"] += 1
            stream_in_flight["max"] = max(stream_in_flight["max"], stream_in_flight["cur"])
            try:
                half = len(good_mp4) // 2
                yield good_mp4[:half]
                await asyncio.sleep(0.08)
                yield good_mp4[half:]
            finally:
                stream_in_flight["cur"] -= 1

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/profile/other/"):
            return httpx.Response(200, json={"status_code": 0, "user": {"uid": UID, "nickname": NICK, "aweme_count": 2}})
        if path.endswith("/aweme/post/"):
            return httpx.Response(
                200,
                json={
                    "status_code": 0,
                    "has_more": 0,
                    "max_cursor": 0,
                    "aweme_list": [
                        _raw_aweme(aid1, _ms(2026, 3, 19), url=f"https://cdn.example.com/{aid1}", desc="作品1"),
                        _raw_aweme(aid2, _ms(2026, 3, 18), url=f"https://cdn.example.com/{aid2}", desc="作品2"),
                    ],
                },
            )
        stream_in_flight["total"] += 1
        return httpx.Response(200, headers={"Content-Type": "video/mp4"}, stream=TrackingStream())

    async def page_fetcher(endpoint: str) -> dict:
        if urlsplit(endpoint).path.endswith("/profile/other/"):
            return {"status_code": 0, "user": {"uid": UID, "nickname": NICK, "aweme_count": 2}}
        await asyncio.sleep(0.05)
        return {
            "status_code": 0,
            "has_more": 0,
            "max_cursor": 0,
            "aweme_list": [
                _raw_aweme(aid1, _ms(2026, 3, 19), url=f"https://cdn.example.com/{aid1}", desc="作品1"),
                _raw_aweme(aid2, _ms(2026, 3, 18), url=f"https://cdn.example.com/{aid2}", desc="作品2"),
            ],
        }

    client = _make_mock_client(handler)
    tids = [native_env.insert_task(f"t-conc-{i}") for i in range(3)]
    try:
        # 2 个手动入口（native_download_by_url / native_download_user）+ 1 个定时同步入口语义（同一临界区函数）
        r_manual1, r_manual2, r_sched = await asyncio.gather(
            native_download_by_url(
                f"https://www.douyin.com/user/{SEC_UID}",
                task_id=tids[0],
                http_client=client,
                page_interval=0.0,
                min_video_bytes=1000,
                progress_interval=0.01,
            ),
            native_download_user(
                f"https://www.douyin.com/user/{SEC_UID}",
                task_id=tids[1],
                http_client=client,
                page_interval=0.0,
                min_video_bytes=1000,
                progress_interval=0.01,
            ),
            native_download_user(
                f"https://www.douyin.com/user/{SEC_UID}",
                task_id=tids[2],
                http_client=client,
                page_interval=0.0,
                min_video_bytes=1000,
                progress_interval=0.01,
            ),
        )
        for r in (r_manual1, r_manual2, r_sched):
            assert r["success"] is True
            assert r["failed_count"] == 0

        m = singleflight.get_singleflight_metrics()
        assert m["max_active_by_key"][f"sec:{SEC_UID}"] == 1
        assert m["max_active_total"] == 1
        assert m["queue_wait_total"] >= 1
        assert stream_in_flight["max"] == 1, "同一博主下载绝不重叠执行"
        # 第 1 个任务下载 2 个文件后，后 2 个排队任务重新扫盘全部跳过（合并结果，不重复下载）
        assert stream_in_flight["total"] == 2
        mp4s = list(native_env.dl_dir.rglob("*.mp4"))
        assert len(mp4s) == 2

        assets = native_env.query("SELECT asset_id FROM media_assets WHERE video_status = 'downloaded'")
        assert len(assets) == 2

        # 单作品入口与其他入口互斥同一 sec_uid
        detail_calls = {"n": 0}

        async def detail_fetcher(endpoint: str) -> dict:
            path = urlsplit(endpoint).path
            if path.endswith("/detail/"):
                detail_calls["n"] += 1
                return {"status_code": 0, "aweme_detail": _raw_aweme(aid1, _ms(2026, 3, 19), url=f"https://cdn.example.com/{aid1}")}
            raise AssertionError(path)

        gw_detail = DouyinMetadataGateway(kwargs={}, page_interval=0.0, page_fetcher=detail_fetcher)
        res_aw = await native_download_aweme(f"https://www.douyin.com/video/{aid1}", task_id=None, gateway=gw_detail, http_client=client, min_video_bytes=1000)
        assert res_aw["success"] is True  # 本地已有 -> 跳过成功
        assert detail_calls["n"] == 1
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# 5. 进度区间单调、不超上界；单作品下载失败与账本无孤儿 URL 行
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_enabled", [False, True])
async def test_progress_monotonic_within_interval_and_no_seed_orphan(native_env, ledger_enabled):
    native_env.set_ledger(ledger_enabled)
    task_id = native_env.insert_task("t-prog", task_type="pipeline")
    good_mp4 = _mp4_bytes(65536)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "video/mp4", "Content-Length": str(len(good_mp4))}, content=good_mp4)

    # 预置 URL 占位行（模拟 seed_items_from_params_in_conn 写入整条 URL 作 aweme_id）
    url = f"https://www.douyin.com/user/{SEC_UID}"
    if ledger_enabled:
        ledger.upsert_items_sync(
            task_id,
            [{"aweme_id": url, "title": url, "status": "pending", "stage": "created"}],
            progress=0.05,
            stage="created",
        )

    async def page_fetcher(endpoint: str) -> dict:
        if urlsplit(endpoint).path.endswith("/profile/other/"):
            return {"status_code": 0, "user": {"uid": UID, "nickname": NICK, "aweme_count": 3}}
        return {
            "status_code": 0,
            "has_more": 0,
            "max_cursor": 0,
            "aweme_list": [
                _raw_aweme("7300000000000006101", _ms(2026, 3, 19), url="https://cdn.example.com/1.mp4", desc="a"),
                _raw_aweme("7300000000000006102", _ms(2026, 3, 18), url="https://cdn.example.com/2.mp4", desc="b"),
                _raw_aweme("7300000000000006103", _ms(2026, 3, 17), url="https://cdn.example.com/3.mp4", desc="c"),
            ],
        }

    # native_download_by_url 内部默认 gateway 用 client 发请求：这里用 MockTransport 同时响应元数据与媒体流
    def full_handler(request: httpx.Request) -> httpx.Response:
        if "cdn.example.com" in str(request.url):
            return handler(request)
        path = request.url.path
        if path.endswith("/profile/other/"):
            return httpx.Response(200, json={"status_code": 0, "user": {"uid": UID, "nickname": NICK, "aweme_count": 3}})
        if path.endswith("/aweme/post/"):
            return httpx.Response(
                200,
                json={
                    "status_code": 0,
                    "has_more": 0,
                    "max_cursor": 0,
                    "aweme_list": [
                        _raw_aweme("7300000000000006101", _ms(2026, 3, 19), url="https://cdn.example.com/1.mp4", desc="a"),
                        _raw_aweme("7300000000000006102", _ms(2026, 3, 18), url="https://cdn.example.com/2.mp4", desc="b"),
                        _raw_aweme("7300000000000006103", _ms(2026, 3, 17), url="https://cdn.example.com/3.mp4", desc="c"),
                    ],
                },
            )
        return httpx.Response(404)

    del page_fetcher
    client = _make_mock_client(full_handler)
    recorded_progress: list[float] = []
    orig_upsert = ledger.upsert_items_sync
    orig_update = ops.update_task_progress

    def spy_upsert(tid, entries, **kw):
        if kw.get("progress") is not None:
            recorded_progress.append(float(kw["progress"]))
        return orig_upsert(tid, entries, **kw)

    async def spy_update(tid, progress, *a, **kw):
        recorded_progress.append(float(progress))
        return await orig_update(tid, progress, *a, **kw)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(ledger, "upsert_items_sync", spy_upsert)
    monkeypatch.setattr(ops, "update_task_progress", spy_update)
    try:
        res = await native_download_by_url(
            url,
            task_id=task_id,
            http_client=client,
            page_interval=0.0,
            progress_start=0.05,
            progress_end=0.4,
            progress_interval=0.01,
        )
    finally:
        monkeypatch.undo()
        await client.aclose()

    assert res["success"] is True and len(res["new_files"]) == 3
    assert recorded_progress, "应产生进度写入"
    assert all(0.05 <= p <= 0.4 + 1e-6 for p in recorded_progress), f"进度越界: {recorded_progress}"

    if ledger_enabled:
        rows = native_env.items(task_id)
        assert url not in {r["aweme_id"] for r in rows}, "预置 URL 占位行必须被清理"
        assert len(rows) == 3
        assert all(r["status"] == "completed" for r in rows)
        # 落盘后进度条目里能看到非零字节进度快照
        assert all(r["bytes_done"] == len(good_mp4) for r in rows)
