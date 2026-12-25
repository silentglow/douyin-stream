from __future__ import annotations

from pathlib import Path

from media_tools.bilibili.cookie_check import (
    STATUS_BLOCKED,
    STATUS_EXPIRED,
    STATUS_VALID,
    BilibiliCookieCheckResult,
)
from media_tools.platform.bilibili import download_up_by_url


def test_download_up_returns_requested_filepaths(tmp_path: Path, monkeypatch) -> None:
    expected_file = tmp_path / "out.mp4"
    expected_file.write_bytes(b"ok")

    captured_opts: dict = {}

    class FakeYDL:
        def __init__(self, opts: dict):
            captured_opts.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url: str, download: bool):
            if not download:
                return {"uploader": "test", "uploader_id": "123"}
            return {"requested_downloads": [{"filepath": str(expected_file)}]}

    monkeypatch.setattr("media_tools.platform.bilibili.YoutubeDL", FakeYDL)
    monkeypatch.setattr("media_tools.platform.bilibili.get_bilibili_cookie_and_account", lambda: ("", ""))
    monkeypatch.setattr("media_tools.platform.bilibili.get_download_path", lambda: tmp_path)

    result = download_up_by_url("https://space.bilibili.com/123", max_counts=None, skip_existing=True)
    assert result["success"] is True
    assert result["new_files"] == [str(expected_file)]
    assert "format" in captured_opts


def test_download_up_reports_entry_metadata_in_progress(tmp_path: Path, monkeypatch) -> None:
    events: list[tuple[float, str, dict]] = []

    class FakeYDL:
        def __init__(self, opts: dict):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url: str, download: bool):
            if not download:
                return {"uploader": "test", "uploader_id": "123"}
            hook = self.opts["progress_hooks"][0]
            hook(
                {
                    "status": "downloading",
                    "downloaded_bytes": 5,
                    "total_bytes": 10,
                    "info": {
                        "title": "视频A",
                        "id": "BV1",
                        "playlist_index": 1,
                        "playlist_count": 3,
                    },
                }
            )
            return {"requested_downloads": []}

    monkeypatch.setattr("media_tools.platform.bilibili.YoutubeDL", FakeYDL)
    monkeypatch.setattr("media_tools.platform.bilibili.get_bilibili_cookie_and_account", lambda: ("", ""))
    monkeypatch.setattr("media_tools.platform.bilibili.get_download_path", lambda: tmp_path)

    download_up_by_url(
        "https://space.bilibili.com/123",
        max_counts=None,
        skip_existing=True,
        progress_cb=lambda percent, message, extra: events.append((percent, message, extra)),
    )

    assert events
    percent, _message, extra = events[0]
    assert percent == 0.5
    assert extra["status"] == "downloading"
    assert extra["title"] == "视频A"
    assert extra["playlist_index"] == 1
    assert extra["playlist_count"] == 3


def test_download_up_adds_cookiefile_when_available(tmp_path: Path, monkeypatch) -> None:
    captured_opts: dict = {}

    class FakeYDL:
        def __init__(self, opts: dict):
            captured_opts.update(opts)
            assert "cookiefile" in opts
            assert Path(opts["cookiefile"]).exists()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url: str, download: bool):
            return {"requested_downloads": []}

    monkeypatch.setattr("media_tools.platform.bilibili.YoutubeDL", FakeYDL)
    monkeypatch.setattr(
        "media_tools.platform.bilibili.get_bilibili_cookie_and_account",
        lambda: ("SESSDATA=xxx", "acc-1"),
    )
    monkeypatch.setattr("media_tools.platform.bilibili.get_download_path", lambda: tmp_path)
    monkeypatch.setattr(
        "media_tools.platform.bilibili.check_bilibili_cookie",
        lambda *a, **kw: BilibiliCookieCheckResult(True, STATUS_VALID, "ok"),
    )

    download_up_by_url("https://space.bilibili.com/123", max_counts=None, skip_existing=True)


def test_download_up_drops_expired_cookie(tmp_path: Path, monkeypatch) -> None:
    """过期 Cookie 会触发 B站 412，应回退为匿名下载而不是附加 Cookie。"""
    captured_opts: dict = {}

    class FakeYDL:
        def __init__(self, opts: dict):
            captured_opts.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url: str, download: bool):
            return {"requested_downloads": []}

    monkeypatch.setattr("media_tools.platform.bilibili.YoutubeDL", FakeYDL)
    monkeypatch.setattr(
        "media_tools.platform.bilibili.get_bilibili_cookie_and_account",
        lambda: ("SESSDATA=stale", "acc-1"),
    )
    monkeypatch.setattr("media_tools.platform.bilibili.get_download_path", lambda: tmp_path)
    monkeypatch.setattr(
        "media_tools.platform.bilibili.check_bilibili_cookie",
        lambda *a, **kw: BilibiliCookieCheckResult(False, STATUS_EXPIRED, "登录态丢失"),
    )
    expired_marks: list[bool] = []
    monkeypatch.setattr(
        "media_tools.platform.bilibili.mark_bilibili_cookie_expired",
        lambda account_id: expired_marks.append(account_id),
    )

    result = download_up_by_url("https://space.bilibili.com/123", max_counts=None, skip_existing=True)

    assert "cookiefile" not in captured_opts
    assert result["cookie_warning"] == "登录态丢失"
    assert result["cookie_status"] == STATUS_EXPIRED
    assert expired_marks == ["acc-1"]


def test_download_up_blocked_cookie_reports_blocked_status_without_marking_expired(
    tmp_path: Path, monkeypatch
) -> None:
    class FakeYDL:
        def __init__(self, opts: dict):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url: str, download: bool):
            return {"requested_downloads": []}

    monkeypatch.setattr("media_tools.platform.bilibili.YoutubeDL", FakeYDL)
    monkeypatch.setattr(
        "media_tools.platform.bilibili.get_bilibili_cookie_and_account",
        lambda: ("SESSDATA=stale", "acc-1"),
    )
    monkeypatch.setattr("media_tools.platform.bilibili.get_download_path", lambda: tmp_path)
    monkeypatch.setattr(
        "media_tools.platform.bilibili.check_bilibili_cookie",
        lambda *a, **kw: BilibiliCookieCheckResult(False, STATUS_BLOCKED, "412 风控"),
    )
    expired_marks: list[str] = []
    monkeypatch.setattr(
        "media_tools.platform.bilibili.mark_bilibili_cookie_expired",
        lambda account_id: expired_marks.append(account_id),
    )

    result = download_up_by_url("https://space.bilibili.com/123", max_counts=None, skip_existing=True)

    assert result["cookie_status"] == STATUS_BLOCKED
    assert expired_marks == []


def test_download_up_reports_failure_when_extraction_returns_none(tmp_path: Path, monkeypatch) -> None:
    """ignoreerrors 吞掉 412 后 extract_info 返回 None，不能误报成功。"""

    class FakeYDL:
        def __init__(self, opts: dict):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url: str, download: bool):
            return None

    monkeypatch.setattr("media_tools.platform.bilibili.YoutubeDL", FakeYDL)
    monkeypatch.setattr("media_tools.platform.bilibili.get_bilibili_cookie_and_account", lambda: ("", ""))
    monkeypatch.setattr("media_tools.platform.bilibili.get_download_path", lambda: tmp_path)

    result = download_up_by_url("https://www.bilibili.com/video/BV1poMv68Ee4", max_counts=None, skip_existing=True)

    assert result["success"] is False
    assert result["new_files"] == []
    assert result["error"]


def test_download_up_direct_proxy_forces_no_proxy(tmp_path: Path, monkeypatch) -> None:
    captured_opts: dict = {}

    class FakeYDL:
        def __init__(self, opts: dict):
            captured_opts.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url: str, download: bool):
            return {"requested_downloads": []}

    class FakeConfig:
        bilibili_proxy = "direct"

    monkeypatch.setattr("media_tools.platform.bilibili.YoutubeDL", FakeYDL)
    monkeypatch.setattr("media_tools.platform.bilibili.get_bilibili_cookie_and_account", lambda: ("", ""))
    monkeypatch.setattr("media_tools.platform.bilibili.get_download_path", lambda: tmp_path)
    monkeypatch.setattr("media_tools.core.config.get_app_config", lambda: FakeConfig())

    download_up_by_url("https://space.bilibili.com/123", max_counts=None, skip_existing=True)

    assert captured_opts["proxy"] == ""


def test_download_up_empty_proxy_inherits_environment(tmp_path: Path, monkeypatch) -> None:
    captured_opts: dict = {}

    class FakeYDL:
        def __init__(self, opts: dict):
            captured_opts.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url: str, download: bool):
            return {"requested_downloads": []}

    class FakeConfig:
        bilibili_proxy = ""

    monkeypatch.setattr("media_tools.platform.bilibili.YoutubeDL", FakeYDL)
    monkeypatch.setattr("media_tools.platform.bilibili.get_bilibili_cookie_and_account", lambda: ("", ""))
    monkeypatch.setattr("media_tools.platform.bilibili.get_download_path", lambda: tmp_path)
    monkeypatch.setattr("media_tools.core.config.get_app_config", lambda: FakeConfig())

    download_up_by_url("https://space.bilibili.com/123", max_counts=None, skip_existing=True)

    assert "proxy" not in captured_opts
