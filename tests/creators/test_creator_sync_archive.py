from __future__ import annotations

from media_tools.creators.sync import _archive_tokens_for_asset, _prune_download_archive


def test_archive_tokens_for_bilibili_asset() -> None:
    assert _archive_tokens_for_asset("bilibili", "bilibili:BV1xx411c7mD") == {"BV1xx411c7mD"}
    assert _archive_tokens_for_asset("bilibili", "bilibili:BV1xx411c7mD:p2") == {"BV1xx411c7mD", "BV1xx411c7mD_p2"}


def test_archive_tokens_for_youtube_asset() -> None:
    assert _archive_tokens_for_asset("youtube", "youtube:abc123") == {"abc123"}
    assert _archive_tokens_for_asset("douyin", "7380000000000000001") == set()


def test_prune_download_archive_removes_only_missing_ids(tmp_path) -> None:
    archive = tmp_path / ".bilibili-download-archive.txt"
    archive.write_text(
        "BiliBili BV1keep\nBiliBili BV1gone\nBiliBili BV1gone_p2\nYoutube keep123\n",
        encoding="utf-8",
    )

    removed = _prune_download_archive(archive, {"BV1gone", "BV1gone_p2"})

    assert removed == 2
    assert archive.read_text(encoding="utf-8").splitlines() == ["BiliBili BV1keep", "Youtube keep123"]


def test_prune_download_archive_noop_without_tokens_or_file(tmp_path) -> None:
    archive = tmp_path / "missing.txt"
    assert _prune_download_archive(archive, {"x"}) == 0

    archive.write_text("BiliBili keep\n", encoding="utf-8")
    assert _prune_download_archive(archive, set()) == 0
