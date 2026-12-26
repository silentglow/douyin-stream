import sqlite3

version = 3


def apply(conn: sqlite3.Connection) -> None:
    """增量添加任务进度账本结构：task_items 表 + task_queue.revision 列。

    只增不改：不修改任何既有列的含义，旧代码切回后可继续正常读写 task_queue。
    """
    from media_tools.store.schema.task_items import create_indexes, create_table

    create_table(conn)
    create_indexes(conn)
    try:
        conn.execute("ALTER TABLE task_queue ADD COLUMN revision INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # 列已存在（例如新库由迁移补齐后重复执行）
