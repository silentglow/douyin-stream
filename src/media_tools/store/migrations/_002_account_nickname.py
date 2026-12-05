import sqlite3

version = 2


def apply(conn: sqlite3.Connection) -> None:
    """Add nickname column so accounts can be identified by platform display name."""
    try:
        conn.execute("ALTER TABLE Accounts_Pool ADD COLUMN nickname TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # Column already exists
