import sqlite3


def create_table(conn: sqlite3.Connection) -> None:
    conn.execute("""
    CREATE TABLE IF NOT EXISTS task_items (
        task_id TEXT NOT NULL,
        aweme_id TEXT NOT NULL,
        title TEXT DEFAULT '',
        stage TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        bytes_done INTEGER DEFAULT 0,
        bytes_total INTEGER DEFAULT 0,
        attempts INTEGER DEFAULT 0,
        error_type TEXT,
        error_msg TEXT,
        local_path TEXT,
        updated_at TEXT,
        PRIMARY KEY (task_id, aweme_id)
    )
    """)


def create_indexes(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE INDEX IF NOT EXISTS idx_task_items_task_id ON task_items(task_id)")
