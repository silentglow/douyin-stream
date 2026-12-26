import sqlite3

# 与 F2 AsyncUserDB 的 29 列保持一致，并额外保留项目历史使用的 avatar 列（共 30 列）。
USER_INFO_WEB_COLUMNS: tuple[tuple[str, str], ...] = (
    ("sec_user_id", "TEXT PRIMARY KEY"),
    ("avatar_url", "TEXT"),
    ("aweme_count", "INTEGER"),
    ("city", "TEXT"),
    ("country", "TEXT"),
    ("favoriting_count", "INTEGER"),
    ("follower_count", "INTEGER"),
    ("following_count", "INTEGER"),
    ("gender", "INTEGER"),
    ("ip_location", "TEXT"),
    ("is_ban", "BOOLEAN"),
    ("is_block", "BOOLEAN"),
    ("is_blocked", "BOOLEAN"),
    ("is_star", "BOOLEAN"),
    ("live_status", "INTEGER"),
    ("mix_count", "INTEGER"),
    ("mplatform_followers_count", "INTEGER"),
    ("nickname", "TEXT"),
    ("nickname_raw", "TEXT"),
    ("room_id", "TEXT"),
    ("school_name", "TEXT"),
    ("short_id", "TEXT"),
    ("signature", "TEXT"),
    ("signature_raw", "TEXT"),
    ("total_favorited", "INTEGER"),
    ("uid", "TEXT"),
    ("unique_id", "TEXT"),
    ("user_age", "INTEGER"),
    ("last_aweme_id", "TEXT"),
    ("avatar", "TEXT"),
)


def create_table(conn: sqlite3.Connection) -> None:
    fields_sql = ", ".join(f"{name} {definition}" for name, definition in USER_INFO_WEB_COLUMNS)
    conn.execute(f"CREATE TABLE IF NOT EXISTS user_info_web ({fields_sql})")


def create_indexes(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_info_web_sec_uid ON user_info_web(sec_user_id)")
