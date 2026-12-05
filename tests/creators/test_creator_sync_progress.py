from __future__ import annotations

from media_tools.core.task_progress import Stage
from media_tools.creators.sync import _make_ytdlp_progress_cb
from media_tools.douyin.core.cancel_registry import (
    clear_download_progress,
    get_download_progress,
    init_download_progress,
)


def test_progress_cb_tracks_current_video_and_dedupes_finished() -> None:
    task_id = "test-ytdlp-progress"
    init_download_progress(task_id, total=2, stage=Stage.DOWNLOADING)
    try:
        cb = _make_ytdlp_progress_cb(task_id, total_hint=2)
        first = {
            "title": "第一个视频",
            "id": "BV1",
            "playlist_index": 1,
            "playlist_count": 2,
            "status": "downloading",
        }
        cb(0.5, "下载中", dict(first))

        info = get_download_progress(task_id)
        assert info is not None
        progress = info["download_progress"]
        assert progress["current_video"] == "第一个视频"
        assert progress["current_index"] == 1
        assert progress["current_video_progress"] == 50.0
        assert progress["total"] == 2

        # 同一视频的视频流/音频流各触发一次 finished，只计一次。
        cb(1.0, "下载完成", {**first, "status": "finished"})
        cb(1.0, "下载完成", {**first, "status": "finished"})
        info = get_download_progress(task_id)
        assert info is not None
        assert info["download_progress"]["downloaded"] == 1

        second = {**first, "title": "第二个视频", "id": "BV2", "playlist_index": 2}
        cb(0.25, "下载中", second)
        info = get_download_progress(task_id)
        assert info is not None
        assert info["download_progress"]["current_index"] == 2
        assert info["download_progress"]["current_video_progress"] == 25.0
    finally:
        clear_download_progress(task_id)


def test_progress_cb_caps_total_to_max_counts() -> None:
    task_id = "test-ytdlp-progress-cap"
    init_download_progress(task_id, total=1, stage=Stage.DOWNLOADING)
    try:
        cb = _make_ytdlp_progress_cb(task_id, total_hint=1)
        # playlist_count 是完整频道数量，max_counts 只下载 1 个时不能拿它当分母。
        cb(
            0.1,
            "下载中",
            {"title": "x", "id": "BVx", "playlist_count": 200, "status": "downloading"},
        )
        info = get_download_progress(task_id)
        assert info is not None
        assert info["download_progress"]["total"] == 1
    finally:
        clear_download_progress(task_id)
