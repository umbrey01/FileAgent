import sqlite3
from datetime import datetime

DB_NAME = "agent.db"

# 进程内只需建表一次的标记
_schema_ready = False


def init_db() -> None:
    """建表（幂等）。可重复调用，也可由入口显式调用。"""
    global _schema_ready
    conn = sqlite3.connect(DB_NAME)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT,
                action TEXT,
                status TEXT,
                detail TEXT,
                created_at TEXT
            )
        """)
        conn.commit()
    finally:
        conn.close()
    _schema_ready = True


def log_action(task_id: str, action: str, status: str, detail: str) -> None:
    """把一条动作记录写进审计表。

    第一次调用会自动建表 —— 这样任何入口（GUI / 命令行 / 评测脚本）
    都不必记得先调 init_db()。否则换一个入口、在一个新目录里第一次运行时，
    sqlite3.connect() 只会创建一个空文件，随后 INSERT 会报
    "no such table: audit_logs"。
    """
    if not _schema_ready:
        init_db()

    conn = sqlite3.connect(DB_NAME)
    try:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO audit_logs (task_id, action, status, detail, created_at) VALUES (?, ?, ?, ?, ?)",
            (task_id, action, status, detail, now),
        )
        conn.commit()
    finally:
        conn.close()
