from __future__ import annotations

from datetime import UTC, datetime

from media_tools.creators.sync import _resolve_sync_plan


def test_incremental_uses_interval_and_skips_existing() -> None:
    recent = datetime.now(UTC).isoformat()
    plan = _resolve_sync_plan("incremental", None, recent)

    assert plan["max_counts"] is None
    assert plan["interval"] is not None
    assert plan["skip_existing"] is True
    assert plan["existing_source"] == "file+db"
    assert plan["mode_label"].startswith("增量")


def test_missing_fetches_full_list_but_skips_downloaded() -> None:
    """补下缺失：必须拉完整列表（interval=None），同时跳过已下载。"""
    plan = _resolve_sync_plan("missing", None, datetime.now(UTC).isoformat())

    assert plan["max_counts"] is None
    assert plan["interval"] is None
    assert plan["skip_existing"] is True
    assert plan["existing_source"] == "file+db"
    assert plan["mode_label"] == "补下未下载"


def test_full_forces_redownload() -> None:
    plan = _resolve_sync_plan("full", None, None)

    assert plan["max_counts"] is None
    assert plan["interval"] is None
    assert plan["skip_existing"] is False
    assert plan["existing_source"] == "file"


def test_batch_size_overrides_mode() -> None:
    plan = _resolve_sync_plan("incremental", 20, datetime.now(UTC).isoformat())

    assert plan["max_counts"] == 20
    assert plan["mode_label"] == "每批 20 个"
