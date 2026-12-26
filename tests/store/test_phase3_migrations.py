from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from media_tools.assets.service import MediaAssetService
from media_tools.core import config as core_config
from media_tools.platform.douyin import _get_user_info_from_db
from media_tools.store import db as store_db
from media_tools.store.db import get_table_pk_columns
from media_tools.store.path_utils import resolve_safe_path


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "phase3.db"
    prev = store_db.get_db_path()
    store_db.close_db_connection()
    store_db.set_db_path(str(db_file))
    store_db.reset_db_cache()
    core_config._settings_cache.clear()
    store_db.init_db(str(db_file))
    dl_dir = tmp_path / "downloads"
    tr_dir = tmp_path / "transcripts"
    dl_dir.mkdir()
    tr_dir.mkdir()
    monkeypatch.setattr("media_tools.core.config.get_download_path", lambda: dl_dir)
    monkeypatch.setattr("media_tools.common.paths.get_transcripts_path", lambda: tr_dir)

    try:
        yield {
            "db_file": db_file,
            "dl_dir": dl_dir,
            "tr_dir": tr_dir,
            "tmp_path": tmp_path,
        }
    finally:
        store_db.close_db_connection()
        store_db.set_db_path(prev)
        store_db.reset_db_cache()
        core_config._settings_cache.clear()


async def _f2_upsert(db_file: Path, sec_uid: str, nickname: str, uid: str = "123456") -> None:
    from f2.apps.douyin.db import AsyncUserDB

    async with AsyncUserDB(str(db_file)) as db:
        await db.add_user_info(sec_user_id=sec_uid, uid=uid, nickname=nickname)


def test_new_db_schema_and_f2_upsert_is_idempotent(isolated_db):
    db_file = isolated_db["db_file"]
    conn = sqlite3.connect(str(db_file))
    try:
        assert get_table_pk_columns(conn, "user_info_web") == ["sec_user_id"]
        tq_cols = {r[1] for r in conn.execute("PRAGMA table_info(task_queue)").fetchall()}
        assert {"priority", "next_run_at"}.issubset(tq_cols)
    finally:
        conn.close()

    asyncio.run(_f2_upsert(db_file, "sec-alpha", "初昵称", "uid-1"))
    asyncio.run(_f2_upsert(db_file, "sec-alpha", "新昵称", "uid-1"))

    conn = sqlite3.connect(str(db_file))
    try:
        rows = conn.execute(
            "SELECT sec_user_id, nickname, uid FROM user_info_web WHERE sec_user_id = ?",
            ("sec-alpha",),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][1] == "新昵称"
        null_rows = conn.execute("SELECT COUNT(*) FROM user_info_web WHERE sec_user_id IS NULL").fetchone()[0]
        assert null_rows == 0
    finally:
        conn.close()


def test_migration_preserves_legacy_users_without_sec_uid(isolated_db):
    with sqlite3.connect(isolated_db["db_file"]) as conn:
        conn.execute("DROP TABLE user_info_web")
        conn.execute("CREATE TABLE user_info_web (uid TEXT PRIMARY KEY, sec_user_id TEXT, nickname TEXT)")
        conn.executemany(
            "INSERT INTO user_info_web VALUES (?, ?, ?)",
            [("one", None, "甲"), ("two", "", "乙"), ("three", "", "丙"), ("four", "sec-4", "丁")],
        )
    for _ in range(2):
        store_db.init_db(str(isolated_db["db_file"]))
    with sqlite3.connect(isolated_db["db_file"]) as conn:
        assert dict(conn.execute("SELECT uid, nickname FROM user_info_web")) == {
            "one": "甲", "two": "乙", "three": "丙", "four": "丁",
        }
        assert conn.execute("SELECT count(*) FROM user_info_web WHERE sec_user_id IS NULL").fetchone()[0] == 3


def test_migration_handles_legacy_uid_pk_with_duplicate_sec_uids(isolated_db):
    db_file = isolated_db["db_file"]
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("DROP TABLE user_info_web")
        conn.execute(
            "CREATE TABLE user_info_web (uid TEXT PRIMARY KEY, sec_user_id TEXT, nickname TEXT, avatar TEXT)"
        )
        conn.executemany(
            "INSERT INTO user_info_web (uid, sec_user_id, nickname, avatar) VALUES (?, ?, ?, ?)",
            [
                ("u1", "sec-dup", "旧昵称1", "a1"),
                ("u2", "sec-dup", "新昵称2", "a2"),
                ("u3", "sec-other", "另一个", "a3"),
            ],
        )
        conn.execute(
            "INSERT INTO user_info_web (uid, sec_user_id, nickname) VALUES (NULL, ?, ?)",
            ("sec-dup", "脏数据行"),
        )
        conn.commit()
    finally:
        conn.close()

    store_db.init_db(str(db_file))

    conn = sqlite3.connect(str(db_file))
    try:
        assert get_table_pk_columns(conn, "user_info_web") == ["sec_user_id"]
        rows = dict(conn.execute("SELECT sec_user_id, nickname FROM user_info_web").fetchall())
        assert rows == {"sec-dup": "脏数据行", "sec-other": "另一个"}
    finally:
        conn.close()

    asyncio.run(_f2_upsert(db_file, "sec-dup", "F2覆盖后", "u9"))
    conn = sqlite3.connect(str(db_file))
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM user_info_web WHERE sec_user_id = 'sec-dup'"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT nickname FROM user_info_web WHERE sec_user_id = 'sec-dup'"
        ).fetchone()[0] == "F2覆盖后"
    finally:
        conn.close()


def test_migration_on_database_without_user_info_table(isolated_db):
    db_file = isolated_db["db_file"]
    conn = sqlite3.connect(str(db_file))
    conn.execute("DROP TABLE user_info_web")
    conn.commit()
    conn.close()

    store_db.init_db(str(db_file))
    asyncio.run(_f2_upsert(db_file, "sec-fresh", "新建表可用"))
    assert _get_user_info_from_db("sec-fresh")[1] == "新建表可用"


def test_get_user_info_from_db_never_falls_back_to_another_creator(isolated_db):
    db_file = isolated_db["db_file"]
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        "INSERT INTO user_info_web (sec_user_id, uid, nickname, aweme_count) VALUES (?, ?, ?, ?)",
        ("sec-real", "111", "真实博主", 42),
    )
    conn.commit()
    conn.close()

    assert _get_user_info_from_db("") == ("", "", 0)
    missing = _get_user_info_from_db("sec-nonexistent")
    assert not missing[1]
    uid, nick, _count = _get_user_info_from_db("sec-real")
    assert uid == "111"
    assert nick == "真实博主"


def test_media_tools_db_path_env_isolates_core_and_config(isolated_db, monkeypatch):
    env_db = isolated_db["tmp_path"] / "env_isolated.db"
    monkeypatch.setenv("MEDIA_TOOLS_DB_PATH", str(env_db))
    store_db.close_db_connection()
    monkeypatch.setattr(store_db, "_db_path", None)

    assert Path(store_db.get_db_path()) == env_db
    assert core_config.get_db_path() == env_db

    store_db.init_db(str(env_db))
    assert Path(store_db.get_db_path()) == env_db

    explicit_db = isolated_db["tmp_path"] / "explicit.db"
    store_db.set_db_path(str(explicit_db))
    assert Path(store_db.get_db_path()) == explicit_db
    monkeypatch.delenv("MEDIA_TOOLS_DB_PATH")
    assert Path(store_db.get_db_path()) == explicit_db


def test_prod_db_copy_migration_preserves_rows_and_prod_untouched(isolated_db):
    src_db = isolated_db["db_file"]
    copy_path = isolated_db["tmp_path"] / "prod_copy.db"
    src_conn = sqlite3.connect(str(src_db))
    try:
        with src_conn:
            src_conn.execute(
                "INSERT OR REPLACE INTO user_info_web (uid, sec_user_id, nickname) VALUES ('u-copy', 'sec-copy', '样本博主')"
            )
            src_conn.execute(
                "INSERT OR REPLACE INTO creators (uid, sec_user_id, nickname, platform) VALUES ('c-copy', 'sec-copy', '博主', 'douyin')"
            )
        bak_conn = sqlite3.connect(str(copy_path))
        try:
            src_conn.backup(bak_conn)
        finally:
            bak_conn.close()
    finally:
        src_conn.close()

    prev = store_db.get_db_path()
    try:
        store_db.close_db_connection()
        store_db.set_db_path(str(copy_path))
        store_db.reset_db_cache()
        store_db.init_db(str(copy_path))
        store_db.init_db(str(copy_path))

        conn_orig = sqlite3.connect(f"file:{src_db.resolve()}?mode=ro", uri=True)
        conn_copy = sqlite3.connect(str(copy_path))
        try:
            orig_creators = conn_orig.execute("SELECT COUNT(*) FROM creators WHERE uid = 'c-copy'").fetchone()[0]
            copy_creators = conn_copy.execute("SELECT COUNT(*) FROM creators WHERE uid = 'c-copy'").fetchone()[0]
            assert orig_creators == 1
            assert orig_creators == copy_creators
            assert get_table_pk_columns(conn_copy, "user_info_web") == ["sec_user_id"]
        finally:
            conn_orig.close()
            conn_copy.close()

        asyncio.run(_f2_upsert(copy_path, "sec-copy-test", "副本验证"))
        assert _get_user_info_from_db("sec-copy-test")[1] == "副本验证"
        assert _get_user_info_from_db("sec-copy")[1] == "样本博主"
    finally:
        store_db.close_db_connection()
        store_db.set_db_path(prev)
        store_db.reset_db_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_enabled", [False, True])
@pytest.mark.parametrize("scenario", ["missing", "empty", "unrelated", "ambiguous", "valid"])
async def test_batch_archive_requires_unique_source_and_nonempty_transcript(
    isolated_db, monkeypatch, ledger_enabled, scenario
):
    from media_tools.transcribe.models import BatchReport
    from media_tools.workers.transcribe import transcribe_files

    download_dir = isolated_db["dl_dir"]
    output_dir = isolated_db["tr_dir"]
    video = download_dir / "first" / "same.mp4"
    other = download_dir / "second" / video.name
    for path in (video, other):
        path.parent.mkdir()
        path.write_bytes(b"video")
    with sqlite3.connect(isolated_db["db_file"]) as conn:
        rows = [("first", "first/same.mp4"), ("second", "second/same.mp4")]
        if scenario == "ambiguous":
            rows.append(("duplicate", "first/same.mp4"))
        conn.executemany(
            "INSERT INTO media_assets(asset_id, creator_uid, title, video_path, video_status, transcript_status) "
            "VALUES (?, 'uid', 'title', ?, 'downloaded', 'pending')", rows,
        )
    entry = {"video_path": str(other if scenario == "unrelated" else video), "success": True}
    if scenario != "missing":
        (output_dir / "note.md").write_text("" if scenario == "empty" else "正文", encoding="utf-8")
        entry["transcript_path"] = "note.md"
    report = BatchReport(total=1, success=1, results=[entry])
    orchestrator = SimpleNamespace(transcribe_batch=AsyncMock(return_value=report))
    monkeypatch.setattr("media_tools.scheduler.ledger.is_ledger_enabled", lambda: ledger_enabled)
    monkeypatch.setattr(core_config, "load_pipeline_config", lambda: SimpleNamespace(output_dir=output_dir))
    monkeypatch.setattr("media_tools.transcribe.service.create_orchestrator", lambda *args, **kwargs: orchestrator)
    result = await transcribe_files("", AsyncMock(), [str(video)], "first", auto_delete=True)
    valid = scenario == "valid"
    assert result["success_count"] == int(valid)
    assert result["failed_count"] == int(not valid)
    assert video.exists() is not valid
    assert other.is_file()
    if not valid:
        assert result["subtasks"][0]["error_type"] == "archive_error"
    with sqlite3.connect(isolated_db["db_file"]) as conn:
        statuses = dict(conn.execute("SELECT asset_id, video_status FROM media_assets"))
        assert statuses["first"] == ("archived" if valid else "downloaded")
        assert statuses["second"] == "downloaded"


def test_archive_completed_transcript_requires_existing_transcript_in_root(isolated_db):
    db_file = isolated_db["db_file"]
    dl_dir = isolated_db["dl_dir"]
    tr_dir = isolated_db["tr_dir"]
    folder = dl_dir / "博主A"
    folder.mkdir()
    video_path = folder / "7300000000000000001_title.mp4"
    video_path.write_bytes(b"\x00\x00\x00\x20ftypisom" + b"0" * 4096)
    rel_video = str(video_path.relative_to(dl_dir))

    conn = sqlite3.connect(str(db_file))
    conn.execute(
        "INSERT INTO media_assets (asset_id, creator_uid, title, video_path, video_status, transcript_status, folder_path) "
        "VALUES (?, ?, ?, ?, 'downloaded', 'pending', ?)",
        ("7300000000000000001", "uid-a", "标题", rel_video, "博主A"),
    )
    conn.commit()
    conn.close()

    missing_tp = tr_dir / "不存在.md"
    assert MediaAssetService.archive_completed_transcript(
        video_path, asset_id="7300000000000000001", transcript_path=missing_tp
    ) == 0
    assert video_path.exists()

    outside_tp = isolated_db["tmp_path"] / "outside.md"
    outside_tp.write_text("外部文稿", encoding="utf-8")
    assert MediaAssetService.archive_completed_transcript(
        video_path, asset_id="7300000000000000001", transcript_path=outside_tp
    ) == 0
    assert video_path.exists()

    real_tp = tr_dir / "sub" / "文稿.md"
    real_tp.parent.mkdir()
    real_tp.write_text("# 正文\n内容", encoding="utf-8")
    archived = MediaAssetService.archive_completed_transcript(
        video_path, asset_id="7300000000000000001", transcript_path=real_tp
    )
    assert archived == 1

    conn = sqlite3.connect(str(db_file))
    row = conn.execute(
        "SELECT video_status, transcript_status, transcript_path FROM media_assets WHERE asset_id = ?",
        ("7300000000000000001",),
    ).fetchone()
    conn.close()
    assert row[0] == "archived"
    assert row[1] == "completed"
    assert not Path(row[2]).is_absolute()
    assert resolve_safe_path(tr_dir, row[2]) == real_tp.resolve()
