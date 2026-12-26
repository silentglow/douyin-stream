from __future__ import annotations

import sqlite3
from datetime import datetime
from types import SimpleNamespace

import pytest

from media_tools.download.native.cookie_pool import (
    AllDouyinCookiesUnavailableError,
    DouyinCookiePoolSession,
    headers_for_cookie,
    is_auth_related_error,
)

CK_A = "sessionid=aaa_token_123456; uifid=uifid_A_value; ttwid=tt_a"
CK_B = "sessionid=bbb_token_123456; ttwid=tt_b"
CK_C = "sessionid=ccc_token_123456; UIFID=uifid_C_value; ttwid=tt_c"


def _account(aid: str, cookie: str, status: str = "active", last_used: str | None = None):
    return SimpleNamespace(
        account_id=aid,
        cookie_data=cookie,
        status=status,
        last_used=last_used,
    )


def _result(status: str):
    return SimpleNamespace(status=status, valid=(status == "valid"))


@pytest.mark.asyncio
async def test_expired_marks_account_and_rotates_to_next_cookie():
    statuses: list[tuple[str, str]] = []
    used: list[str] = []
    check_results = {CK_A: "expired"}

    async def checker(cookie: str, timeout: float = 10.0):
        return _result(check_results.get(cookie, "valid"))

    accounts = [
        _account("acc-a", CK_A, last_used=None),
        _account("acc-b", CK_B, last_used="2026-12-20T10:00:00"),
    ]
    session = DouyinCookiePoolSession(
        account_lister=lambda: accounts,
        checker=checker,
        status_marker=lambda aid, st: statuses.append((aid, st)),
        usage_marker=lambda aid: used.append(aid),
        base_headers={"User-Agent": "UA"},
        config_cookie="",
    )
    await session.start()
    assert session.current_cookie == CK_A
    assert session.client.headers.get("uifid") == "uifid_A_value"
    assert "x-tt-argus" in session.client.headers

    rotated = await session.handle_auth_failure("元数据接口 status_code=8 未登录", http_status=200, api_status_code=8)
    assert rotated is True
    assert statuses == [("acc-a", "expired")]
    assert session.current_account_id == "acc-b"
    assert session.current_cookie == CK_B
    assert session.client.headers.get("uifid") is None
    assert session.client.headers.get("x-tt-argus") is None
    assert session.client.headers.get("cookie") == CK_B
    assert session.gateway._headers.get("uifid") is None
    assert session.gateway._headers.get("Cookie") == CK_B
    assert used == ["acc-a", "acc-b"]
    await session.aclose()


@pytest.mark.asyncio
async def test_blocked_and_error_statuses_never_mark_account_expired():
    statuses: list[tuple[str, str]] = []
    check_map = {CK_A: "blocked", CK_B: "error"}
    accounts = [_account("acc-a", CK_A), _account("acc-b", CK_B), _account("acc-c", CK_C)]

    async def checker(cookie: str, timeout: float = 10.0):
        return _result(check_map.get(cookie, "valid"))

    session = DouyinCookiePoolSession(
        account_lister=lambda: accounts,
        checker=checker,
        status_marker=lambda aid, st: statuses.append((aid, st)),
        base_headers={"User-Agent": "UA"},
        config_cookie="",
    )
    await session.start()
    assert await session.handle_auth_failure("HTTP 403", http_status=403) is True
    assert session.current_cookie == CK_B
    assert await session.handle_auth_failure("HTTP 403", http_status=403) is True
    assert session.current_cookie == CK_C
    assert statuses == []
    await session.aclose()


@pytest.mark.asyncio
async def test_pool_exhaustion_raises_all_unavailable_and_supports_config_fallback():
    statuses: list[tuple[str, str]] = []

    async def checker(cookie: str, timeout: float = 10.0):
        if "config_token" in cookie:
            return _result("valid")
        return _result("expired")

    accounts = [_account("acc-a", CK_A)]
    config_ck = "sessionid=config_token_123456; ttwid=tt_cfg"
    session = DouyinCookiePoolSession(
        account_lister=lambda: accounts,
        checker=checker,
        status_marker=lambda aid, st: statuses.append((aid, st)),
        base_headers={"User-Agent": "UA"},
        config_cookie=config_ck,
    )
    await session.start()
    assert await session.handle_auth_failure("HTTP 401", http_status=401) is True
    assert session.current_key == "__config__"
    assert session.current_account_id == ""

    with pytest.raises(AllDouyinCookiesUnavailableError):
        await session.handle_auth_failure("HTTP 403", http_status=403)
    assert statuses == [("acc-a", "expired")]
    await session.aclose()


@pytest.mark.asyncio
async def test_empty_pool_raises_and_non_auth_error_returns_false():
    async def checker(cookie: str, timeout: float = 10.0):
        return _result("valid")

    session = DouyinCookiePoolSession(
        account_lister=list,
        checker=checker,
        base_headers={"User-Agent": "UA"},
        config_cookie="",
    )
    with pytest.raises(AllDouyinCookiesUnavailableError):
        await session.start()

    session2 = DouyinCookiePoolSession(
        account_lister=lambda: [_account("acc-a", CK_A)],
        checker=checker,
        base_headers={"User-Agent": "UA"},
        config_cookie="",
    )
    await session2.start()
    assert await session2.handle_auth_failure("Read timeout while downloading") is False
    assert session2.current_cookie == CK_A
    await session2.aclose()


@pytest.mark.asyncio
async def test_exhaustion_check_runs_on_each_current_cookie():
    checked: list[str] = []

    async def checker(cookie: str, timeout: float = 10.0):
        checked.append(cookie)
        return _result("expired")

    marked: list[tuple[str, str]] = []
    session = DouyinCookiePoolSession(
        account_lister=lambda: [_account("acc-a", CK_A), _account("acc-b", CK_B)],
        checker=checker,
        status_marker=lambda aid, st: marked.append((aid, st)),
        base_headers={"User-Agent": "UA"},
        config_cookie="",
    )
    await session.start()
    assert await session.handle_auth_failure("status_code=8", api_status_code=8) is True
    with pytest.raises(AllDouyinCookiesUnavailableError):
        await session.handle_auth_failure("status_code=8", api_status_code=8)
    assert checked == [CK_A, CK_B]
    assert marked == [("acc-a", "expired"), ("acc-b", "expired")]
    await session.aclose()


def test_headers_for_cookie_strips_stale_fingerprints():
    base = {"User-Agent": "UA", "Cookie": "old", "uifid": "old_u", "x-tt-argus": "1", "Referer": "https://www.douyin.com/"}
    h = headers_for_cookie(base, "sessionid=xyz")
    assert "uifid" not in {k.lower() for k in h}
    assert "x-tt-argus" not in {k.lower() for k in h}
    assert h["Cookie"] == "sessionid=xyz"
    assert h["User-Agent"] == "UA"


def test_is_auth_related_error_classification():
    assert is_auth_related_error("boom", http_status=403) is True
    assert is_auth_related_error("boom", api_status_code=8) is True
    assert is_auth_related_error("argus 风控拦截") is True
    assert is_auth_related_error("connection reset by peer", http_status=502) is False


def test_lru_sort_normalizes_legacy_sqlite_and_iso_timestamps():
    accounts = [
        _account("new_iso", CK_A, last_used="2026-12-26T16:00:00.100000"),
        _account("never_used", CK_B, last_used=None),
        _account("old_sqlite_utc", CK_C, last_used="2026-12-26 07:00:00"),
    ]
    session = DouyinCookiePoolSession(
        account_lister=lambda: accounts,
        base_headers={"User-Agent": "UA"},
        config_cookie="",
    )
    candidates = session._default_candidates()
    assert [c[0] for c in candidates] == ["never_used", "old_sqlite_utc", "new_iso"]


@pytest.mark.asyncio
async def test_pool_start_and_checker_do_not_pollute_other_accounts_lru(tmp_path, monkeypatch):
    from media_tools.core import config as core_config
    from media_tools.store import db as store_db

    db_file = tmp_path / "lru.db"
    prev = store_db.get_db_path()
    store_db.close_db_connection()
    store_db.set_db_path(str(db_file))
    store_db.init_db(str(db_file))
    core_config._settings_cache.clear()
    try:
        conn = sqlite3.connect(str(db_file))
        for aid, ck in (("acc-a", CK_A), ("acc-b", CK_B)):
            conn.execute(
                "INSERT INTO Accounts_Pool (account_id, platform, cookie_data, status) VALUES (?, 'douyin', ?, 'active')",
                (aid, ck),
            )
        conn.commit()
        conn.close()

        session = DouyinCookiePoolSession(base_headers={"User-Agent": "UA"}, config_cookie="")
        await session.start()
        assert session.current_account_id == "acc-a"
        await session.aclose()

        conn = sqlite3.connect(str(db_file))
        rows = dict(conn.execute("SELECT account_id, last_used FROM Accounts_Pool").fetchall())
        conn.close()
        assert rows["acc-b"] is None
        assert rows["acc-a"] is not None
        datetime.fromisoformat(rows["acc-a"])
    finally:
        store_db.close_db_connection()
        store_db.set_db_path(prev)
        store_db.reset_db_cache()
        core_config._settings_cache.clear()
