"""POST /tasks/transcribe/asset 接口测试。

覆盖：成功派发、素材不存在 -> 404、视频文件缺失 -> 409。
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from media_tools.api.app import app


def _asset(video_path: str = "a1.mp4", video_status: str = "downloaded") -> dict:
    return {
        "asset_id": "a1",
        "creator_uid": "u1",
        "source_url": "",
        "video_path": video_path,
        "video_status": video_status,
        "transcript_status": "failed",
    }


def test_transcribe_asset_dispatches_without_redownload(tmp_path: Path) -> None:
    from media_tools.api.routers import tasks as tasks_router

    (tmp_path / "a1.mp4").write_bytes(b"x")

    with (
        patch.object(tasks_router.AssetRepository, "find_by_id", return_value=_asset()),
        patch.object(tasks_router, "get_download_path", return_value=tmp_path),
        patch("media_tools.assets.service.MediaAssetService.mark_transcribe_running") as mark_running,
        patch.object(
            tasks_router,
            "dispatch_new_task",
            new=AsyncMock(return_value={"task_id": "t1", "status": "started"}),
        ) as dispatch,
    ):
        client = TestClient(app)
        resp = client.post("/api/v1/tasks/transcribe/asset", json={"asset_id": "a1"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["task_id"] == "t1"
    assert body["file_count"] == 1

    mark_running.assert_called_once()
    payload = dispatch.call_args.args[2]
    assert payload["file_paths"] == [str(tmp_path / "a1.mp4")]
    assert payload["asset_ids"] == ["a1"]


def test_transcribe_asset_404_when_asset_missing(tmp_path: Path) -> None:
    from media_tools.api.routers import tasks as tasks_router

    with (
        patch.object(tasks_router.AssetRepository, "find_by_id", return_value=None),
        patch.object(tasks_router, "get_download_path", return_value=tmp_path),
    ):
        client = TestClient(app)
        resp = client.post("/api/v1/tasks/transcribe/asset", json={"asset_id": "nope"})

    assert resp.status_code == 404


def test_transcribe_asset_409_when_video_not_on_disk(tmp_path: Path) -> None:
    from media_tools.api.routers import tasks as tasks_router

    with (
        patch.object(tasks_router.AssetRepository, "find_by_id", return_value=_asset("missing.mp4")),
        patch.object(tasks_router, "get_download_path", return_value=tmp_path),
        patch.object(
            tasks_router,
            "dispatch_new_task",
            new=AsyncMock(return_value={"task_id": "t1", "status": "started"}),
        ) as dispatch,
    ):
        client = TestClient(app)
        resp = client.post("/api/v1/tasks/transcribe/asset", json={"asset_id": "a1"})

    assert resp.status_code == 409
    assert resp.json()["message"]["video_status"] == "downloaded"
    dispatch.assert_not_called()
