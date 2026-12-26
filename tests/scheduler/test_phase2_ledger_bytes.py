from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from media_tools.core import background
from media_tools.core import config as core_config
from media_tools.scheduler import ledger
from media_tools.store import db as store_db


@pytest.fixture()
def ledger_db(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "test.db"
    prev_path = store_db.get_db_path()
    store_db.set_db_path(str(db_file))
    store_db.close_db_connection()
    store_db.reset_db_cache()
    store_db.init_db(str(db_file))
    core_config._settings_cache.clear()
    monkeypatch.setattr(background, "_main_loop", None, raising=False)
    core_config._set_system_setting("task_ledger_enabled", "true")

    def _insert_task(task_id: str) -> None:
        conn = store_db.open_db_connection(str(db_file))
        try:
            conn.execute(
                "INSERT INTO task_queue (task_id, task_type, payload, status, progress, create_time, update_time, revision) "
                "VALUES (?, 'pipeline', '{}', 'RUNNING', 0.05, datetime('now'), datetime('now'), 1)",
                (task_id,),
            )
            conn.commit()
        finally:
            conn.close()

    def _item_row(task_id: str, aweme_id: str) -> dict:
        import sqlite3

        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM task_items WHERE task_id = ? AND aweme_id = ?",
                (task_id, aweme_id),
            ).fetchone()
            return dict(row) if row else {}
        finally:
            conn.close()

    try:
        yield SimpleNamespace(insert_task=_insert_task, item=_item_row)
    finally:
        store_db.close_db_connection()
        store_db.set_db_path(prev_path)
        store_db.reset_db_cache()
        core_config._settings_cache.clear()


def _serialize_task_row(task_id: str) -> dict:
    import sqlite3

    conn = store_db.open_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        items = [
            dict(r)
            for r in conn.execute("SELECT * FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
        ]
    finally:
        conn.close()
    return ledger.serialize_task(dict(row), items)


def test_bytes_none_preserves_existing_values_and_zero_overwrites(ledger_db):
    ledger_db.insert_task("t-bytes")
    snap = ledger.upsert_items_sync(
        "t-bytes",
        [{"aweme_id": "111", "title": "视频A", "status": ledger.ITEM_RUNNING, "stage": "downloading", "bytes_done": 512, "bytes_total": 2048}],
        progress=0.1,
        stage="downloading",
    )
    assert snap is not None
    row = ledger_db.item("t-bytes", "111")
    assert row["bytes_done"] == 512
    assert row["bytes_total"] == 2048

    # 不传 bytes_done/bytes_total（None）时保留旧值
    ledger.upsert_items_sync(
        "t-bytes",
        [{"aweme_id": "111", "title": "视频A", "status": ledger.ITEM_RUNNING, "stage": "downloading"}],
        stage="downloading",
    )
    row = ledger_db.item("t-bytes", "111")
    assert row["bytes_done"] == 512
    assert row["bytes_total"] == 2048

    # 显式传 0 可清零
    ledger.upsert_items_sync(
        "t-bytes",
        [{"aweme_id": "111", "status": ledger.ITEM_RUNNING, "bytes_done": 0, "bytes_total": 0}],
        stage="downloading",
    )
    row = ledger_db.item("t-bytes", "111")
    assert row["bytes_done"] == 0
    assert row["bytes_total"] == 0


def test_running_item_exposes_real_byte_percentage(ledger_db):
    ledger_db.insert_task("t-pct")
    ledger.upsert_items_sync(
        "t-pct",
        [
            {
                "aweme_id": "222",
                "title": "视频B",
                "status": ledger.ITEM_RUNNING,
                "stage": "downloading",
                "bytes_done": 1024,
                "bytes_total": 4096,
            }
        ],
        progress=0.1,
        stage="downloading",
        list_complete=True,
    )
    data = _serialize_task_row("t-pct")
    payload = json.loads(data["payload"])
    pp = payload["pipeline_progress"]
    assert pp["download"]["current_progress"] == 25
    assert pp["download"]["bytes_done"] == 1024
    assert pp["download"]["bytes_total"] == 4096
    f0 = pp["files"][0]
    assert f0["stage"] == "下载中 25%"
    assert f0["current_progress"] == 25

    # 字节继续推进且 live_stage_map 为泛化“下载中”时，实时百分比仍优先展示
    ledger.upsert_items_sync(
        "t-pct",
        [{"aweme_id": "222", "status": ledger.ITEM_RUNNING, "bytes_done": 2048}],
        stage="downloading",
    )
    conn = store_db.open_db_connection()
    try:
        conn.execute(
            "UPDATE task_queue SET payload = json_set(payload, '$.pipeline_progress.files', json('[{\"title\":\"视频B\",\"status\":\"running\",\"stage\":\"下载中\"}]')) WHERE task_id = ?",
            ("t-pct",),
        )
        conn.commit()
    finally:
        conn.close()
    pp2 = json.loads(_serialize_task_row("t-pct")["payload"])["pipeline_progress"]
    assert pp2["files"][0]["stage"] == "下载中 50%"


def test_unknown_content_length_shows_bytes_not_fake_percentage(ledger_db):
    ledger_db.insert_task("t-nolen")
    ledger.upsert_items_sync(
        "t-nolen",
        [
            {
                "aweme_id": "333",
                "title": "视频C",
                "status": ledger.ITEM_RUNNING,
                "stage": "downloading",
                "bytes_done": 2 * 1024 * 1024,
                "bytes_total": 0,
            }
        ],
        progress=0.1,
        stage="downloading",
        list_complete=True,
    )
    pp = json.loads(_serialize_task_row("t-nolen")["payload"])["pipeline_progress"]
    assert "current_progress" not in pp["download"]
    assert pp["files"][0]["stage"] == "下载中 2.0MB"
    assert "%" not in pp["files"][0]["stage"]
