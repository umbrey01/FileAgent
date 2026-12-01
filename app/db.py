"""持久层门面：保留原有公开接口，实际读写交给 app.store。

为什么还留这一层：
- agent.py 只依赖 log_action()，不需要知道表结构、SQL、SQLite 的细节
- 将来要把审计日志换到 PostgreSQL，只改 store.py，agent 一行不动

这层很薄（约 20 行行），但它把「接口」和「实现」分开了 —— 这就是依赖倒置。
"""

from __future__ import annotations

from app.store import DEFAULT_DB, init_schema, log_audit

DB_NAME = DEFAULT_DB

# 进程内是否已确认建表，避免每次写日志都跑一遍 DDL
_schema_ready = False


def init_db() -> None:
    """建表（幂等）。可重复调用，也可由入口显式调用。"""
    global _schema_ready
    init_schema(DB_NAME)
    _schema_ready = True


def log_action(task_id: str, action: str, status: str, detail: str) -> None:
    """把一条动作记录写进审计表。

    第一次调用会自动建表 —— 这样任何入口（GUI / 命令行 / 评测脚本）
    都不必记得先调 init_db()。否则换一个入口、在一个新目录里第一次运行时，
    sqlite3.connect() 只会创建一个空文件，随后 INSERT 会报
    "no such table: audit_logs"。
    """
    global _schema_ready
    if not _schema_ready:
        init_db()
    log_audit(DB_NAME, task_id, action, status, detail)
