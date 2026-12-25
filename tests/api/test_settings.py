from unittest.mock import patch

from fastapi.testclient import TestClient

from media_tools.api.app import app


def test_get_settings():
    client = TestClient(app)
    response = client.get("/api/v1/settings")
    assert response.status_code == 200
    assert "qwen_configured" in response.json()


def _pool_row(acc_id: str, status: str) -> dict:
    return {
        "id": acc_id,
        "status": status,
        "last_used": None,
        "remark": "",
        "create_time": "",
        "nickname": "",
    }


def test_get_settings_counts_only_active_accounts_as_ready() -> None:
    by_platform = {
        "douyin": [_pool_row("d1", "expired")],
        "qwen": [_pool_row("q1", "expired"), _pool_row("q2", "active")],
        "bilibili": [_pool_row("b1", "expired")],
        "youtube": [],
    }

    with (
        patch(
            "media_tools.api.routers.settings.AccountRepository.list_by_platform",
            side_effect=lambda platform: by_platform.get(platform, []),
        ),
        patch("media_tools.api.routers.settings.get_config") as mock_cfg,
        patch("media_tools.api.routers.settings.has_qwen_auth_state", return_value=True),
    ):
        mock_cfg.return_value.has_cookie.return_value = False
        resp = TestClient(app).get("/api/v1/settings")

    assert resp.status_code == 200
    summary = resp.json()["status_summary"]
    assert summary["douyin_accounts_count"] == 1
    assert summary["douyin_active_accounts_count"] == 0
    assert summary["douyin_ready"] is False
    assert summary["bilibili_accounts_count"] == 1
    assert summary["bilibili_active_accounts_count"] == 0
    assert summary["bilibili_ready"] is False
    assert summary["qwen_accounts_count"] == 2
    assert summary["qwen_active_accounts_count"] == 1
    assert summary["qwen_ready"] is True
    assert summary["can_download"] is False
    assert summary["can_transcribe"] is True
    assert summary["can_run_pipeline"] is False


def test_get_settings_all_pool_accounts_expired_not_ready() -> None:
    by_platform = {
        "douyin": [],
        "qwen": [_pool_row("q1", "expired")],
        "bilibili": [],
        "youtube": [],
    }

    with (
        patch(
            "media_tools.api.routers.settings.AccountRepository.list_by_platform",
            side_effect=lambda platform: by_platform.get(platform, []),
        ),
        patch("media_tools.api.routers.settings.get_config") as mock_cfg,
        patch("media_tools.api.routers.settings.has_qwen_auth_state", return_value=True),
    ):
        mock_cfg.return_value.has_cookie.return_value = False
        summary = TestClient(app).get("/api/v1/settings").json()["status_summary"]

    assert summary["qwen_ready"] is False
    assert summary["can_transcribe"] is False


def test_add_douyin_account_with_expired_cookie_creates_expired() -> None:
    from media_tools.douyin.core.cookie_check import DouyinCookieCheckResult

    with (
        patch("media_tools.api.routers.settings.AccountRepository.create") as mock_create,
        patch("media_tools.api.routers.settings.persist_nickname"),
        patch(
            "media_tools.douyin.core.cookie_check.check_douyin_cookie",
            return_value=DouyinCookieCheckResult(False, "expired", "未登录", 200),
        ),
    ):
        resp = TestClient(app).post(
            "/api/v1/settings/douyin",
            json={"cookie_string": "sessionid=stale1234567890", "remark": ""},
        )

    assert resp.status_code == 200
    assert mock_create.call_args.kwargs["status"] == "expired"


def test_add_douyin_account_with_blocked_cookie_keeps_active() -> None:
    from media_tools.douyin.core.cookie_check import DouyinCookieCheckResult

    with (
        patch("media_tools.api.routers.settings.AccountRepository.create") as mock_create,
        patch("media_tools.api.routers.settings.persist_nickname"),
        patch(
            "media_tools.douyin.core.cookie_check.check_douyin_cookie",
            return_value=DouyinCookieCheckResult(False, "blocked", "风控", 403),
        ),
    ):
        resp = TestClient(app).post(
            "/api/v1/settings/douyin",
            json={"cookie_string": "sessionid=stale1234567890", "remark": ""},
        )

    assert resp.status_code == 200
    assert mock_create.call_args.kwargs["status"] == "active"
