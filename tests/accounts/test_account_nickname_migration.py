"""Accounts_Pool 昵称列迁移测试。

老库（缺 nickname 列）启动一次 init_db 后应补上该列，且已有账号数据保留。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from media_tools.store.db import init_db


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def test_fresh_db_has_nickname_column(tmp_path: Path) -> None:
    db = tmp_path / "fresh.db"
    init_db(str(db))
    with sqlite3.connect(db) as conn:
        assert "nickname" in _columns(conn, "Accounts_Pool")


def test_legacy_db_upgrades_in_place_and_preserves_data(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            """
            CREATE TABLE Accounts_Pool (
                account_id TEXT PRIMARY KEY,
                platform TEXT,
                cookie_data TEXT,
                status TEXT DEFAULT 'active',
                last_used TIMESTAMP,
                create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "INSERT INTO Accounts_Pool (account_id, platform, cookie_data) VALUES ('acc-1', 'bilibili', 'cookie')"
        )
        conn.commit()

    init_db(str(db))

    with sqlite3.connect(db) as conn:
        cols = _columns(conn, "Accounts_Pool")
        assert "nickname" in cols
        row = conn.execute("SELECT account_id, nickname FROM Accounts_Pool WHERE account_id = 'acc-1'").fetchone()
    assert row == ("acc-1", "")
