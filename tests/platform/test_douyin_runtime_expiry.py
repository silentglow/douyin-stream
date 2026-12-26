from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from media_tools.douyin.core.cookie_check import DouyinCookieCheckResult
from media_tools.platform.douyin import (
    _confirm_and_mark_douyin_expired,
    _find_active_douyin_account_id_by_cookie,
)


def test_runtime_recheck_marks_expired_when_confirmed() -> None:
    marked: list[tuple[str, ...]] = []
    manager = SimpleNamespace(mark_account_status=lambda *args: marked.append(args))
    with (
        patch(
            "media_tools.douyin.core.cookie_check.check_douyin_cookie",
            new=AsyncMock(return_value=DouyinCookieCheckResult(False, "expired", "未登录", 200)),
        ),
        patch("media_tools.core.cookie_manager.get_cookie_manager", return_value=manager) as mock_get,
    ):
        ok = asyncio.run(_confirm_and_mark_douyin_expired("sessionid=old; UIFID=x", "dy-1"))

    assert ok is True
    assert marked == [("douyin", "dy-1", "expired")]
    assert mock_get.called


def test_runtime_recheck_does_not_mark_on_blocked_or_error() -> None:
    for status in ("blocked", "error", "missing"):
        marked: list[tuple[str, ...]] = []
        manager = SimpleNamespace(mark_account_status=lambda *args, bucket=marked: bucket.append(args))
        with (
            patch(
                "media_tools.douyin.core.cookie_check.check_douyin_cookie",
                new=AsyncMock(return_value=DouyinCookieCheckResult(False, status, "异常", 403)),
            ),
            patch("media_tools.core.cookie_manager.get_cookie_manager", return_value=manager),
        ):
            ok = asyncio.run(_confirm_and_mark_douyin_expired("sessionid=abc; UIFID=x", "dy-1"))

        assert ok is False, f"status={status} 不应被标记为 expired"
        assert marked == []


def test_runtime_recheck_does_not_mark_when_probe_raises() -> None:
    manager = SimpleNamespace(mark_account_status=lambda *args: (_ for _ in ()).throw(AssertionError("不应写库")))
    with (
        patch(
            "media_tools.douyin.core.cookie_check.check_douyin_cookie",
            new=AsyncMock(side_effect=RuntimeError("network timeout")),
        ),
        patch("media_tools.core.cookie_manager.get_cookie_manager", return_value=manager),
    ):
        assert asyncio.run(_confirm_and_mark_douyin_expired("sessionid=abc", "dy-1")) is False


def test_runtime_recheck_skips_empty_account_id() -> None:
    check = AsyncMock()
    with patch("media_tools.douyin.core.cookie_check.check_douyin_cookie", new=check):
        assert asyncio.run(_confirm_and_mark_douyin_expired("sessionid=abc", "")) is False
    check.assert_not_called()


def test_find_active_douyin_account_id_by_cookie_matches_only_active() -> None:
    accounts = [
        SimpleNamespace(account_id="expired-1", status="expired", cookie_data="sessionid=same"),
        SimpleNamespace(account_id="active-1", status="active", cookie_data="sessionid=target"),
    ]
    manager = SimpleNamespace(list_accounts=lambda platform: accounts)
    with patch("media_tools.core.cookie_manager.get_cookie_manager", return_value=manager):
        assert _find_active_douyin_account_id_by_cookie("sessionid=target") == "active-1"
        # expired 账号不会被选中用于覆盖（仅匹配 active）
        assert _find_active_douyin_account_id_by_cookie("sessionid=same") == ""
        assert _find_active_douyin_account_id_by_cookie("") == ""
