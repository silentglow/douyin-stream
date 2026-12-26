import sqlite3

version = 4


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    from media_tools.store.db import get_table_columns

    if not _table_exists(conn, table):
        return
    if column not in get_table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _migrate_user_info_web(conn: sqlite3.Connection) -> None:
    conn.execute("SAVEPOINT migrate_user_info_web")
    try:
        _ensure_user_info_web(conn)
    except sqlite3.Error:
        conn.execute("ROLLBACK TO migrate_user_info_web")
        raise
    finally:
        conn.execute("RELEASE migrate_user_info_web")


def _ensure_user_info_web(conn: sqlite3.Connection) -> None:
    from media_tools.store.db import get_table_pk_columns
    from media_tools.store.schema.user_info import USER_INFO_WEB_COLUMNS
    from media_tools.store.schema.user_info import create_table as create_user_info_table

    expected_cols = {name for name, _ in USER_INFO_WEB_COLUMNS}
    if _table_exists(conn, "user_info_web"):
        from media_tools.store.db import get_table_columns

        if expected_cols.issubset(get_table_columns(conn, "user_info_web")) and (
            get_table_pk_columns(conn, "user_info_web") == ["sec_user_id"]
        ):
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_user_info_web_sec_uid ON user_info_web(sec_user_id)"
            )
            return

    if not _table_exists(conn, "user_info_web"):
        create_user_info_table(conn)
    else:
        for name, definition in USER_INFO_WEB_COLUMNS:
            col_def = "TEXT" if name == "sec_user_id" else definition
            _add_column_if_missing(conn, "user_info_web", name, col_def)

    pk_cols = get_table_pk_columns(conn, "user_info_web")
    if pk_cols != ["sec_user_id"]:
        # 旧表主键是 uid（TEXT PRIMARY KEY），F2 的 INSERT OR REPLACE (sec_user_id=...)
        # 会因 uid 为 NULL 冲突报错；重建为 sec_user_id 主键表并保留原有数据。
        names = [name for name, _ in USER_INFO_WEB_COLUMNS]
        cols_sql = ", ".join(names)
        fields_sql = ", ".join(f"{name} {definition}" for name, definition in USER_INFO_WEB_COLUMNS)
        conn.execute(f"CREATE TABLE user_info_web__p3 ({fields_sql})")
        selected = ", ".join("NULLIF(sec_user_id, '')" if name == "sec_user_id" else name for name in names)
        conn.execute(
            f"INSERT OR REPLACE INTO user_info_web__p3 ({cols_sql}) "
            f"SELECT {selected} FROM user_info_web ORDER BY rowid ASC"
        )
        conn.execute("DROP TABLE user_info_web")
        conn.execute("ALTER TABLE user_info_web__p3 RENAME TO user_info_web")
    else:
        conn.execute(
            """
            DELETE FROM user_info_web
            WHERE sec_user_id IS NOT NULL
              AND rowid NOT IN (
                  SELECT MAX(rowid) FROM user_info_web WHERE sec_user_id IS NOT NULL GROUP BY sec_user_id
              )
            """
        )

    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_info_web_sec_uid ON user_info_web(sec_user_id)")


def apply(conn: sqlite3.Connection) -> None:
    """阶段 3：user_info_web 对齐 F2 30 列超集，task_queue 增加 priority / next_run_at。"""
    _migrate_user_info_web(conn)

    if _table_exists(conn, "task_queue"):
        _add_column_if_missing(conn, "task_queue", "priority", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "task_queue", "next_run_at", "DATETIME")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_queue_status_priority "
            "ON task_queue(status, priority, create_time)"
        )


def ensure_user_info_web_structure(conn: sqlite3.Connection) -> None:
    """幂等结构自愈：即使 schema_version 已是最新，也保证 user_info_web 主键与列对齐。"""
    _migrate_user_info_web(conn)
