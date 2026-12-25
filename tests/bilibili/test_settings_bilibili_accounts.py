from __future__ import annotations

from unittest.mock import patch

from fastapi.testclient import TestClient

from media_tools.api.app import app
from media_tools.bilibili.cookie_check import (
    STATUS_BLOCKED,
    STATUS_EXPIRED,
    STATUS_VALID,
    BilibiliCookieCheckResult,
)


def test_add_and_delete_bilibili_account() -> None:
    client = TestClient(app)
    account_id = "test-account-id"

    persisted: list[tuple[str, str, str]] = []

    with (
        patch("media_tools.api.routers.settings.AccountRepository.create"),
        patch("media_tools.api.routers.settings.AccountRepository.delete", return_value=1),
        patch(
            "media_tools.api.routers.settings.AccountRepository.list_by_platform",
            return_value=[{"id": account_id, "platform": "bilibili", "remark": "test", "status": "active"}],
        ),
        patch(
            "media_tools.api.routers.settings.check_bilibili_cookie",
            return_value=BilibiliCookieCheckResult(True, STATUS_VALID, "ok", nickname="up主"),
        ),
        patch(
            "media_tools.api.routers.settings.persist_nickname",
            side_effect=lambda platform, acc_id, nickname: persisted.append((platform, acc_id, nickname)),
        ),
    ):
        add_resp = client.post(
            "/api/v1/settings/bilibili/accounts",
            json={"cookie_string": "SESSDATA=abcdefghijklmnopqrstuvwxyz1234567890", "remark": "test"},
        )
        assert add_resp.status_code == 200
        account_id = add_resp.json()["account_id"]
        # 导入时自动取昵称，便于设置页识别账号
        assert persisted == [("bilibili", account_id, "up主")]

        del_resp = client.delete(f"/api/v1/settings/bilibili/accounts/{account_id}")
        assert del_resp.status_code == 200


def test_delete_bilibili_account_404_when_missing() -> None:
    client = TestClient(app)
    with patch("media_tools.api.routers.settings.AccountRepository.delete", return_value=0):
        resp = client.delete("/api/v1/settings/bilibili/accounts/does-not-exist")
        assert resp.status_code == 404


def test_check_bilibili_cookie_input() -> None:
    client = TestClient(app)
    with patch(
        "media_tools.api.routers.settings.check_bilibili_cookie",
        return_value=BilibiliCookieCheckResult(True, STATUS_VALID, "ok", nickname="tester"),
    ):
        resp = client.post(
            "/api/v1/settings/bilibili/cookie/check",
            json={"cookie_string": "SESSDATA=ok; DedeUserID=42"},
        )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["source"] == "input"
    assert payload["result"]["valid"] is True
    assert payload["result"]["nickname"] == "tester"


def test_check_bilibili_cookie_persists_expired_status() -> None:
    client = TestClient(app)
    marked: list[tuple[str, str, str]] = []

    class FakeCookieManager:
        def mark_account_status(self, platform: str, account_id: str, status: str) -> None:
            marked.append((platform, account_id, status))

    with (
        patch(
            "media_tools.api.routers.settings.AccountRepository.get_cookie_data",
            return_value="SESSDATA=stale; DedeUserID=42",
        ),
        patch(
            "media_tools.api.routers.settings.check_bilibili_cookie",
            return_value=BilibiliCookieCheckResult(False, STATUS_EXPIRED, "登录态丢失"),
        ),
        patch(
            "media_tools.api.routers.settings.get_cookie_manager",
            return_value=FakeCookieManager(),
        ),
    ):
        resp = client.post(
            "/api/v1/settings/bilibili/cookie/check",
            json={"account_id": "acc-1"},
        )

    assert resp.status_code == 200
    assert resp.json()["source"] == "account"
    assert marked == [("bilibili", "acc-1", "expired")]


def test_check_bilibili_cookie_persists_nickname() -> None:
    client = TestClient(app)
    persisted: list[tuple[str, str, str]] = []

    with (
        patch(
            "media_tools.api.routers.settings.AccountRepository.get_cookie_data",
            return_value="SESSDATA=ok; DedeUserID=42",
        ),
        patch(
            "media_tools.api.routers.settings.check_bilibili_cookie",
            return_value=BilibiliCookieCheckResult(True, STATUS_VALID, "ok", nickname="测试UP"),
        ),
        patch(
            "media_tools.api.routers.settings.get_cookie_manager",
            return_value=type("M", (), {"mark_account_status": lambda *a, **k: None})(),
        ),
        patch(
            "media_tools.api.routers.settings.persist_nickname",
            side_effect=lambda platform, acc_id, nickname: persisted.append((platform, acc_id, nickname)),
        ),
    ):
        resp = client.post(
            "/api/v1/settings/bilibili/cookie/check",
            json={"account_id": "acc-1"},
        )

    assert resp.status_code == 200
    assert persisted == [("bilibili", "acc-1", "测试UP")]


def test_check_bilibili_cookie_valid_restores_expired_to_active() -> None:
    client = TestClient(app)
    marked: list[tuple[str, str, str]] = []

    class FakeCookieManager:
        def mark_account_status(self, platform: str, account_id: str, status: str) -> None:
            marked.append((platform, account_id, status))

    with (
        patch(
            "media_tools.api.routers.settings.AccountRepository.get_cookie_data",
            return_value="SESSDATA=fresh; DedeUserID=42",
        ),
        patch(
            "media_tools.api.routers.settings.check_bilibili_cookie",
            return_value=BilibiliCookieCheckResult(True, STATUS_VALID, "ok"),
        ),
        patch(
            "media_tools.api.routers.settings.get_cookie_manager",
            return_value=FakeCookieManager(),
        ),
        patch("media_tools.api.routers.settings.persist_nickname"),
    ):
        resp = client.post(
            "/api/v1/settings/bilibili/cookie/check",
            json={"account_id": "acc-expired"},
        )

    assert resp.status_code == 200
    assert marked == [("bilibili", "acc-expired", "active")]


def test_check_bilibili_cookie_blocked_does_not_change_status() -> None:
    client = TestClient(app)

    with (
        patch(
            "media_tools.api.routers.settings.AccountRepository.get_cookie_data",
            return_value="SESSDATA=ok; DedeUserID=42",
        ),
        patch(
            "media_tools.api.routers.settings.check_bilibili_cookie",
            return_value=BilibiliCookieCheckResult(False, STATUS_BLOCKED, "风控拦截"),
        ),
        patch("media_tools.api.routers.settings.get_cookie_manager") as mock_mgr,
        patch("media_tools.api.routers.settings.persist_nickname"),
    ):
        resp = client.post(
            "/api/v1/settings/bilibili/cookie/check",
            json={"account_id": "acc-1"},
        )

    assert resp.status_code == 200
    mock_mgr.return_value.mark_account_status.assert_not_called()


def test_add_bilibili_account_with_expired_cookie_creates_expired() -> None:
    client = TestClient(app)
    with (
        patch("media_tools.api.routers.settings.AccountRepository.create") as mock_create,
        patch("media_tools.api.routers.settings.persist_nickname"),
        patch(
            "media_tools.api.routers.settings.check_bilibili_cookie",
            return_value=BilibiliCookieCheckResult(False, STATUS_EXPIRED, "登录态丢失"),
        ),
    ):
        resp = client.post(
            "/api/v1/settings/bilibili/accounts",
            json={"cookie_string": "SESSDATA=stalevalue1234567890; DedeUserID=42", "remark": ""},
        )

    assert resp.status_code == 200
    assert mock_create.call_args.kwargs["status"] == "expired"


def test_add_bilibili_account_with_blocked_cookie_keeps_active() -> None:
    client = TestClient(app)
    with (
        patch("media_tools.api.routers.settings.AccountRepository.create") as mock_create,
        patch("media_tools.api.routers.settings.persist_nickname"),
        patch(
            "media_tools.api.routers.settings.check_bilibili_cookie",
            return_value=BilibiliCookieCheckResult(False, STATUS_BLOCKED, "风控拦截"),
        ),
    ):
        resp = client.post(
            "/api/v1/settings/bilibili/accounts",
            json={"cookie_string": "SESSDATA=stalevalue1234567890; DedeUserID=42", "remark": ""},
        )

    assert resp.status_code == 200
    assert mock_create.call_args.kwargs["status"] == "active"
