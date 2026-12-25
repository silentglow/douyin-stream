from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from media_tools.api.app import app


@patch("media_tools.api.routers.douyin.SecUserIdFetcher.get_sec_user_id", new_callable=AsyncMock)
@patch("media_tools.api.routers.douyin.DouyinHandler.fetch_user_profile", new_callable=AsyncMock)
@patch("media_tools.api.routers.douyin.DouyinHandler.fetch_user_post_videos")
def test_get_metadata(mock_fetch_user_post_videos, mock_fetch_user_profile, mock_get_sec_user_id):
    # Mock sec_user_id
    mock_get_sec_user_id.return_value = "MS4wLjABAAAAQ09FeL2ALZletbVLqDXBPDKuu76XXy6xvdkszy2PLiZR-SI5-VO3TEQSkzB92aKb"

    # Mock user_profile
    class MockProfile:
        nickname = "Test User"
        avatar_larger = "https://example.com/avatar.jpg"

    mock_fetch_user_profile.return_value = MockProfile()

    # Mock user_post async generator
    async def mock_generator(*args, **kwargs):
        class MockAweme:
            aweme_id = "1234567890"
            desc = "Test Video"
            create_time = 1620000000
            video_play_addr = {"cover": "https://example.com/cover.jpg"}

        yield MockAweme()

    mock_fetch_user_post_videos.side_effect = mock_generator

    client = TestClient(app)
    url = "https://douyin.com/user/MS4wLjABAAAAQ09FeL2ALZletbVLqDXBPDKuu76XXy6xvdkszy2PLiZR-SI5-VO3TEQSkzB92aKb"
    response = client.get(f"/api/v1/douyin/metadata?url={url}&max_counts=5")
    assert response.status_code == 200
    data = response.json()
    assert "creator" in data
    assert "videos" in data
    assert isinstance(data["videos"], list)


@patch("media_tools.api.routers.douyin.SecUserIdFetcher.get_sec_user_id", new_callable=AsyncMock)
@patch("media_tools.api.routers.douyin.DouyinHandler.fetch_user_profile", new_callable=AsyncMock)
def test_get_metadata_translates_f2_403(mock_fetch_user_profile, mock_get_sec_user_id):
    from f2.exceptions.api_exceptions import APIResponseError

    mock_get_sec_user_id.return_value = "MS4wLjABAAAAQ09FeL2ALZletbVLqDXBPDKuu76XXy6xvdkszy2PLiZR-SI5-VO3TEQSkzB92aKb"
    mock_fetch_user_profile.side_effect = APIResponseError("HTTP状态码错误：", 403)

    client = TestClient(app)
    url = "https://douyin.com/user/MS4wLjABAAAAQ09FeL2ALZletbVLqDXBPDKuu76XXy6xvdkszy2PLiZR-SI5-VO3TEQSkzB92aKb"
    response = client.get(f"/api/v1/douyin/metadata?url={url}&max_counts=5")

    assert response.status_code == 502
    assert "403" in response.json()["message"]


@patch("media_tools.api.routers.douyin.SecUserIdFetcher.get_sec_user_id", new_callable=AsyncMock)
@patch("media_tools.api.routers.douyin.DouyinHandler.fetch_user_profile", new_callable=AsyncMock)
def test_get_metadata_translates_f2_rate_limit(mock_fetch_user_profile, mock_get_sec_user_id):
    from f2.exceptions.api_exceptions import APIRateLimitError

    mock_get_sec_user_id.return_value = "MS4wLjABAAAAQ09FeL2ALZletbVLqDXBPDKuu76XXy6xvdkszy2PLiZR-SI5-VO3TEQSkzB92aKb"
    mock_fetch_user_profile.side_effect = APIRateLimitError("HTTP状态码错误：", 429)

    client = TestClient(app)
    url = "https://douyin.com/user/MS4wLjABAAAAQ09FeL2ALZletbVLqDXBPDKuu76XXy6xvdkszy2PLiZR-SI5-VO3TEQSkzB92aKb"
    response = client.get(f"/api/v1/douyin/metadata?url={url}&max_counts=5")

    assert response.status_code == 429


@patch("media_tools.douyin.core.cookie_check.check_douyin_cookie", new_callable=AsyncMock)
def test_cookie_check_endpoint(mock_check):
    from media_tools.douyin.core.cookie_check import DouyinCookieCheckResult

    mock_check.return_value = DouyinCookieCheckResult(True, "valid", "Cookie 有效", 200, nickname="测试")

    client = TestClient(app)
    response = client.post("/api/v1/douyin/cookie/check", json={"cookie_string": "sessionid=abc; UIFID=x"})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "success"
    assert body["source"] == "input"
    assert body["result"]["valid"] is True
    assert body["result"]["nickname"] == "测试"


@patch("media_tools.accounts.repository.persist_nickname")
@patch("media_tools.core.cookie_manager.get_cookie_manager")
@patch("media_tools.accounts.repository.AccountRepository.get_cookie_data", return_value="sessionid=abc; UIFID=x")
@patch("media_tools.douyin.core.cookie_check.check_douyin_cookie", new_callable=AsyncMock)
def test_cookie_check_persists_nickname_for_account(
    mock_check, mock_get_cookie_data, mock_get_manager, mock_persist
):
    from media_tools.douyin.core.cookie_check import DouyinCookieCheckResult

    mock_check.return_value = DouyinCookieCheckResult(True, "valid", "Cookie 有效", 200, nickname="测试昵称")

    client = TestClient(app)
    response = client.post("/api/v1/douyin/cookie/check", json={"account_id": "acc-1"})

    assert response.status_code == 200
    mock_get_cookie_data.assert_called_once_with("acc-1", "douyin")
    mock_get_manager.return_value.get_cookie.assert_not_called()
    mock_get_manager.return_value.mark_account_status.assert_called_once_with("douyin", "acc-1", "active")
    mock_persist.assert_called_once_with("douyin", "acc-1", "测试昵称")


@patch("media_tools.accounts.repository.persist_nickname")
@patch("media_tools.core.cookie_manager.get_cookie_manager")
@patch("media_tools.accounts.repository.AccountRepository.get_cookie_data", return_value="sessionid=stale; UIFID=x")
@patch("media_tools.douyin.core.cookie_check.check_douyin_cookie", new_callable=AsyncMock)
def test_cookie_check_marks_expired_account(
    mock_check, mock_get_cookie_data, mock_get_manager, mock_persist
):
    from media_tools.douyin.core.cookie_check import DouyinCookieCheckResult

    mock_check.return_value = DouyinCookieCheckResult(False, "expired", "未登录", 200)

    client = TestClient(app)
    response = client.post("/api/v1/douyin/cookie/check", json={"account_id": "acc-expired"})

    assert response.status_code == 200
    assert response.json()["result"]["status"] == "expired"
    mock_get_manager.return_value.mark_account_status.assert_called_once_with("douyin", "acc-expired", "expired")
    mock_persist.assert_not_called()


@patch("media_tools.core.cookie_manager.get_cookie_manager")
@patch("media_tools.accounts.repository.AccountRepository.get_cookie_data", return_value="sessionid=abc; UIFID=x")
@patch("media_tools.douyin.core.cookie_check.check_douyin_cookie", new_callable=AsyncMock)
def test_cookie_check_blocked_does_not_change_account_status(
    mock_check, mock_get_cookie_data, mock_get_manager
):
    from media_tools.douyin.core.cookie_check import DouyinCookieCheckResult

    mock_check.return_value = DouyinCookieCheckResult(False, "blocked", "风控拦截", 403)

    client = TestClient(app)
    response = client.post("/api/v1/douyin/cookie/check", json={"account_id": "acc-blocked"})

    assert response.status_code == 200
    mock_get_manager.return_value.mark_account_status.assert_not_called()


@patch("media_tools.core.cookie_manager.get_cookie_manager")
@patch("media_tools.accounts.repository.AccountRepository.get_cookie_data", return_value="")
def test_cookie_check_missing_account_returns_404(mock_get_cookie_data, mock_get_manager):
    client = TestClient(app)
    response = client.post("/api/v1/douyin/cookie/check", json={"account_id": "missing"})

    assert response.status_code == 404


@patch("media_tools.api.routers.settings.persist_nickname")
@patch("media_tools.douyin.core.cookie_check.check_douyin_cookie", new_callable=AsyncMock)
@patch("media_tools.api.routers.settings.AccountRepository.create")
def test_add_douyin_account_fetches_nickname(mock_create, mock_check, mock_persist):
    from media_tools.douyin.core.cookie_check import DouyinCookieCheckResult

    mock_check.return_value = DouyinCookieCheckResult(True, "valid", "Cookie 有效", 200, nickname="新账号")

    client = TestClient(app)
    response = client.post(
        "/api/v1/settings/douyin",
        json={"cookie_string": "sessionid=abc; UIFID=x", "remark": ""},
    )

    assert response.status_code == 200
    account_id = response.json()["account_id"]
    mock_create.assert_called_once()
    mock_persist.assert_called_once_with("douyin", account_id, "新账号")
