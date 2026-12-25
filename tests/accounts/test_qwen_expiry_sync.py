from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from media_tools.accounts.quota import QwenNotLoggedInError, QuotaSnapshot, claim_equity_quota


def _make_memory_db(rows: list[tuple[str, str, str, str]]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE Accounts_Pool("
        "account_id TEXT PRIMARY KEY, platform TEXT, cookie_data TEXT, remark TEXT, "
        "status TEXT DEFAULT 'active', auth_state_path TEXT DEFAULT '')"
    )
    conn.executemany(
        "INSERT INTO Accounts_Pool(account_id, platform, cookie_data, remark, status, auth_state_path) "
        "VALUES(?,?,?,?,?,?)",
        [
            (acc_id, "qwen", "tongyi_sso_ticket=abcdefghijklmnopqrstuvwxyz123456", remark, status, path)
            for acc_id, remark, status, path in rows
        ],
    )
    conn.commit()
    return conn


def test_get_qwen_account_status_marks_expired_on_not_login() -> None:
    from media_tools.accounts import status as qwen_status

    conn = _make_memory_db(
        [
            ("q1", "过期号", "active", "data/auth/q1.json"),
            ("q2", "网络波动号", "active", "data/auth/q2.json"),
        ]
    )

    async def _fake_snapshot(*, account_id: str = "", **kwargs):  # noqa: ARG001
        if account_id == "q1":
            raise QwenNotLoggedInError("账号权限不足: 未登录")
        raise RuntimeError("connection timed out")

    with (
        patch("media_tools.accounts.status.get_db_connection", lambda: conn),
        patch("media_tools.accounts.status.get_quota_snapshot", side_effect=_fake_snapshot),
    ):
        result = asyncio.run(qwen_status.get_qwen_account_status())

    assert result["status"] == "success"
    by_id = {row["account_id"]: row for row in result["accounts"]}
    assert by_id["q1"]["status"] == "expired"
    assert by_id["q2"]["status"] == "active"

    statuses = {
        row["account_id"]: row["status"]
        for row in conn.execute("SELECT account_id, status FROM Accounts_Pool").fetchall()
    }
    assert statuses == {"q1": "expired", "q2": "active"}


def test_manual_claim_marks_not_login_expired_and_continues_other_accounts() -> None:
    from media_tools.accounts import status as qwen_status

    conn = _make_memory_db(
        [
            ("q1", "一号", "active", "data/auth/q1.json"),
            ("q2", "二号", "active", "data/auth/q2.json"),
            ("q3", "已过期号", "expired", "data/auth/q3.json"),
        ]
    )

    attempted: list[str] = []

    async def _fake_claim(*, account_id: str, **kwargs):  # noqa: ARG001
        attempted.append(account_id)
        if account_id == "q1":
            raise QwenNotLoggedInError("账号权限不足: 未登录")
        snap = QuotaSnapshot(raw={}, used_upload=0, total_upload=100, remaining_upload=100, gratis_upload=False, free=True)
        return SimpleNamespace(claimed=False, reason="quota-unchanged", before_snapshot=snap, after_snapshot=snap)

    marked: list[tuple[str, str, str]] = []
    fake_mgr = SimpleNamespace(
        mark_account_status=lambda platform, account_id, status: marked.append((platform, account_id, status))
    )

    with (
        patch("media_tools.accounts.status.get_db_connection", lambda: conn),
        patch("media_tools.accounts.status.claim_equity_quota", side_effect=_fake_claim),
        patch("media_tools.core.cookie_manager.get_cookie_manager", return_value=fake_mgr),
    ):
        result = asyncio.run(qwen_status.claim_qwen_quota())

    assert result["status"] == "success"
    assert attempted == ["q1", "q2"]
    assert marked == [("qwen", "q1", "expired")]
    by_id = {r["account_id"]: r for r in result["results"]}
    assert by_id["q1"]["status"] == "expired"
    assert by_id["q2"]["status"] == "skipped"
    assert by_id["q2"]["reason"] == "quota-unchanged"
    assert by_id["q3"]["status"] == "skipped"
    assert by_id["q3"]["reason"] == "account-expired"


def test_auto_claim_job_isolates_accounts_and_marks_expired(monkeypatch) -> None:
    from media_tools.api.routers import scheduler as scheduler_router

    targets = [
        SimpleNamespace(account_id="q1", remark="一号", status="active", auth_state_path="data/auth/q1.json"),
        SimpleNamespace(account_id="q2", remark="风控号", status="active", auth_state_path="data/auth/q2.json"),
        SimpleNamespace(account_id="q3", remark="旧过期号", status="expired", auth_state_path="data/auth/q3.json"),
        SimpleNamespace(account_id="q4", remark="二号", status="active", auth_state_path="data/auth/q4.json"),
    ]
    monkeypatch.setattr("media_tools.accounts.db_account_pool.load_qwen_accounts_from_db", lambda: targets)
    monkeypatch.setattr("media_tools.accounts.quota.has_claimed_equity_today", lambda account_id: False)

    attempted: list[str] = []

    async def _fake_claim(*, account_id: str, **kwargs):  # noqa: ARG001
        attempted.append(account_id)
        if account_id == "q1":
            raise QwenNotLoggedInError("账号权限不足: 未登录")
        if account_id == "q2":
            raise RuntimeError("403 Forbidden 风控拦截")
        snap = QuotaSnapshot(raw={}, used_upload=0, total_upload=60, remaining_upload=120, gratis_upload=False, free=True)
        return SimpleNamespace(claimed=True, reason="claimed-60min", before_snapshot=snap, after_snapshot=snap)

    marked: list[tuple[str, str, str]] = []
    fake_mgr = SimpleNamespace(
        mark_account_status=lambda platform, account_id, status: marked.append((platform, account_id, status))
    )
    monkeypatch.setattr("media_tools.accounts.status.claim_equity_quota", _fake_claim)
    monkeypatch.setattr("media_tools.core.cookie_manager.get_cookie_manager", lambda: fake_mgr)

    scheduler_router._auto_claim_qwen_quota()

    assert attempted == ["q1", "q2", "q4"]
    assert marked == [("qwen", "q1", "expired")]


def test_claim_equity_quota_reraises_not_login_from_trigger() -> None:
    snap = QuotaSnapshot(raw={}, used_upload=0, total_upload=100, remaining_upload=100, gratis_upload=False, free=True)
    with (
        patch("media_tools.accounts.quota.has_claimed_equity_today", return_value=False),
        patch("media_tools.accounts.quota.resolve_qwen_cookie_string", return_value="cookie=abc"),
        patch("media_tools.accounts.quota.get_quota_snapshot", new=AsyncMock(return_value=snap)),
        patch(
            "media_tools.accounts.quota.trigger_equity_claim_via_api",
            new=AsyncMock(side_effect=QwenNotLoggedInError("账号权限不足: 未登录")),
        ),
    ):
        with pytest.raises(QwenNotLoggedInError):
            asyncio.run(
                claim_equity_quota(account_id="q1", auth_state_path=Path("data/auth/q1.json"), force=True)
            )


def test_claim_equity_quota_unchanged_does_not_write_claim_record() -> None:
    snap = QuotaSnapshot(raw={}, used_upload=0, total_upload=100, remaining_upload=100, gratis_upload=False, free=True)
    with (
        patch("media_tools.accounts.quota.has_claimed_equity_today", return_value=False),
        patch("media_tools.accounts.quota.resolve_qwen_cookie_string", return_value="cookie=abc"),
        patch("media_tools.accounts.quota.get_quota_snapshot", new=AsyncMock(return_value=snap)),
        patch("media_tools.accounts.quota.trigger_equity_claim_via_api", new=AsyncMock(return_value={})),
        patch("media_tools.accounts.quota._write_equity_claim_record") as mock_write,
    ):
        result = asyncio.run(
            claim_equity_quota(account_id="q1", auth_state_path=Path("data/auth/q1.json"), force=False)
        )

    assert result.claimed is False
    assert result.reason == "quota-unchanged"
    mock_write.assert_not_called()


def test_get_quota_snapshot_raises_on_not_login_payload() -> None:
    from media_tools.accounts import quota as quota_mod

    fake_api = SimpleNamespace(dispose=AsyncMock())
    with (
        patch.object(quota_mod, "RequestsApiContext", return_value=fake_api),
        patch.object(quota_mod, "resolve_qwen_cookie_string", return_value="cookie=abc"),
        patch.object(
            quota_mod,
            "api_json",
            new=AsyncMock(return_value={"success": False, "errorCode": "NOT_LOGIN", "errorMsg": "未登录"}),
        ),
    ):
        with pytest.raises(QwenNotLoggedInError):
            asyncio.run(quota_mod.get_quota_snapshot(auth_state_path=Path("data/auth/q1.json")))
    fake_api.dispose.assert_awaited_once()


def test_get_quota_snapshot_converts_http_401_to_not_login() -> None:
    from media_tools.accounts import quota as quota_mod

    fake_api = SimpleNamespace(dispose=AsyncMock())
    with (
        patch.object(quota_mod, "RequestsApiContext", return_value=fake_api),
        patch.object(quota_mod, "resolve_qwen_cookie_string", return_value="cookie=abc"),
        patch.object(
            quota_mod,
            "api_json",
            new=AsyncMock(side_effect=RuntimeError("API request failed: 401 Unauthorized https://api.qianwen.com")),
        ),
    ):
        with pytest.raises(QwenNotLoggedInError):
            asyncio.run(quota_mod.get_quota_snapshot(auth_state_path=Path("data/auth/q1.json")))


def test_orchestrator_marks_auth_failed_qwen_account_expired(tmp_path, monkeypatch) -> None:
    from media_tools.accounts.service import AccountPoolService
    from media_tools.core.config import AppConfig
    from media_tools.transcribe.models import AccountPool
    from media_tools.transcribe.service import OrchestratorV2

    monkeypatch.setenv("PIPELINE_OUTPUT_DIR", str(tmp_path / "transcripts"))
    monkeypatch.setenv("PIPELINE_DELETE_AFTER_EXPORT", "false")

    cfg = AppConfig()
    orch = OrchestratorV2(config=cfg, auth_state_path=Path("dummy.json"))
    pool_service = AccountPoolService(auth_state_path=Path("dummy.json"))
    orch._account_pool_service = pool_service
    accounts = [
        {"account_id": "q1", "auth_state_path": Path("q1.json")},
        {"account_id": "q2", "auth_state_path": Path("q2.json")},
    ]
    pool_service._account_pool = AccountPool(accounts)

    async def _fake_flow(*, file_path, auth_state_path, **kwargs):  # noqa: ANN001,ARG001
        if str(auth_state_path) == "q1.json":
            # 消息里含 "401"，同时模拟带 recordStatus 文本，确认不会被误判为平台不可用
            raise RuntimeError("recordStatus=40 detail: API request failed: 401 unauthorized")
        return SimpleNamespace(export_path=tmp_path / "out.md")

    marked: list[tuple[str, str, str]] = []
    fake_mgr = SimpleNamespace(
        mark_account_status=lambda platform, account_id, status: marked.append((platform, account_id, status)),
        mark_account_used=lambda *args: None,
    )
    monkeypatch.setattr("media_tools.transcribe.service.run_real_flow", _fake_flow)
    monkeypatch.setattr("media_tools.transcribe.service._lookup_video_title", lambda _p: None)
    monkeypatch.setattr("media_tools.transcribe.service._lookup_creator_folder", lambda _p: None)
    monkeypatch.setattr(
        "media_tools.assets.service.MediaAssetService.find_asset_id_for_video_path",
        staticmethod(lambda _p: None),
    )
    monkeypatch.setattr("media_tools.core.cookie_manager.get_cookie_manager", lambda: fake_mgr)

    video = tmp_path / "sample.mp4"
    video.write_bytes(b"video")
    result = asyncio.run(orch._transcribe_single_video(video))

    assert result.success is True
    assert result.account_id == "q2"
    assert marked == [("qwen", "q1", "expired")]
