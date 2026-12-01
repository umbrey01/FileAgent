"""存储层：SQLite 上的三张表，以及一组只做数据读写的函数。

设计要点（面试可讲的三条）：

1. Repository 模式
   上层（service / api）只调用这里的函数，不写一行 SQL。
   换数据库时只改这个文件，业务代码不动。

2. 状态转移用「条件更新」实现乐观并发控制
   UPDATE ... WHERE id = ? AND status = ?
   只有当前状态等于预期值时才更新成功，靠 rowcount 判断。
   这就是幂等的来源：同一个请求重复到达，只有第一次生效。

3. 每条操作都是短事务
   connect() 用上下文管理器包住「开连接 → 执行 → 提交/回滚 → 关闭」，
   避免长事务把库锁住。
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

# 默认库位置：可用环境变量 AGENT_DB 覆盖（部署时指向挂载卷）
DEFAULT_DB = os.environ.get("AGENT_DB", "agent.db")

# transition() 只允许更新这几个列，避免调用方拼列名造成注入
UPDATABLE = {"error", "stats", "model"}


# ---------------------------------------------------------------- 连接与建表

def now() -> str:
    """统一的时间戳格式：ISO 8601，带本地时区，可直接按字符串排序。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


@contextmanager
def connect(db_path: str | Path = DEFAULT_DB) -> Iterator[sqlite3.Connection]:
    """打开一个短事务。

    用 row_factory=Row，让查询结果可以按列名取值（row["status"]），
    比按位置取值（row[4]）可读且不易错。
    """
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")   # SQLite 默认不启用外键约束
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id          TEXT PRIMARY KEY,
    instruction TEXT NOT NULL,
    root_path   TEXT NOT NULL,
    model       TEXT NOT NULL,
    status      TEXT NOT NULL,
    error       TEXT,
    stats       TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_items (
    task_id  TEXT    NOT NULL,
    seq      INTEGER NOT NULL,
    src      TEXT    NOT NULL,
    dst      TEXT    NOT NULL,
    action   TEXT    NOT NULL DEFAULT 'move',
    status   TEXT    NOT NULL DEFAULT 'ok',
    reason   TEXT    NOT NULL DEFAULT '',
    executed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (task_id, seq),
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_items_task_status ON plan_items(task_id, status);

CREATE TABLE IF NOT EXISTS audit_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT,
    action     TEXT,
    status     TEXT,
    detail     TEXT,
    created_at TEXT
);
"""


def init_schema(db_path: str | Path = DEFAULT_DB) -> None:
    """建表（幂等）。WAL 模式让「读」和「写」不互相阻塞。"""
    path = Path(db_path)
    if str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)


# -------------------------------------------------------------------- 任务

def _task_row(row: sqlite3.Row) -> dict:
    task = dict(row)
    task["stats"] = json.loads(task.get("stats") or "{}")
    return task


def create_task(
    db_path: str | Path,
    *,
    task_id: str,
    instruction: str,
    root_path: str,
    model: str,
    status: str = "pending",
) -> dict:
    """插入一条任务，返回它的完整记录。"""
    ts = now()
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO tasks (id, instruction, root_path, model, status, stats, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, '{}', ?, ?)",
            (task_id, instruction, str(root_path), model, status, ts, ts),
        )
    return get_task(db_path, task_id)


def get_task(db_path: str | Path, task_id: str) -> dict | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _task_row(row) if row else None


def transition(
    db_path: str | Path,
    task_id: str,
    expected: str,
    new_status: str,
    **fields: object,
) -> bool:
    """状态转移：只有当前状态等于 expected 时才生效。

    返回 True  = 本次调用完成了转移
    返回 False = 状态已被别人改过（重复请求、或非法转移）

    幂等的关键就在这里：并发或重复的请求只有第一个能拿到 True。
    """
    bad = set(fields) - UPDATABLE
    if bad:
        raise ValueError(f"不可更新的列: {sorted(bad)}")

    sets = ["status = ?", "updated_at = ?"]
    params: list[object] = [new_status, now()]
    for column, value in fields.items():
        sets.append(f"{column} = ?")
        params.append(json.dumps(value, ensure_ascii=False) if column == "stats" else value)
    params.extend([task_id, expected])

    sql = f"UPDATE tasks SET {', '.join(sets)} WHERE id = ? AND status = ?"
    with connect(db_path) as conn:
        return conn.execute(sql, params).rowcount == 1


# ---------------------------------------------------------------- 计划条目

def save_plan_items(db_path: str | Path, task_id: str, items: list[dict]) -> int:
    """整批写入计划条目（executemany，一次事务）。"""
    rows = [
        (
            task_id,
            seq,
            str(item.get("src", "")),
            str(item.get("dst", "")),
            str(item.get("action", "move")),
            str(item.get("status", "ok")),
            str(item.get("reason", "")),
        )
        for seq, item in enumerate(items)
    ]
    with connect(db_path) as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO plan_items (task_id, seq, src, dst, action, status, reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    return len(rows)


def list_plan_items(
    db_path: str | Path,
    task_id: str,
    *,
    status: str | None = None,
    offset: int = 0,
    limit: int = 50,
) -> list[dict]:
    """分页读取计划条目。321 条计划不可能一次塞给前端。"""
    sql = "SELECT seq, src, dst, action, status, reason, executed FROM plan_items WHERE task_id = ?"
    params: list[object] = [task_id]
    if status:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY seq LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    with connect(db_path) as conn:
        return [dict(row) for row in conn.execute(sql, params)]


def count_plan_items(db_path: str | Path, task_id: str, status: str | None = None) -> int:
    sql = "SELECT COUNT(*) FROM plan_items WHERE task_id = ?"
    params: list[object] = [task_id]
    if status:
        sql += " AND status = ?"
        params.append(status)
    with connect(db_path) as conn:
        return int(conn.execute(sql, params).fetchone()[0])


def mark_items_executed(db_path: str | Path, task_id: str, seqs: list[int]) -> None:
    """标记这些条目已被执行（为断点续跑留出依据）。"""
    if not seqs:
        return
    with connect(db_path) as conn:
        conn.executemany(
            "UPDATE plan_items SET executed = 1 WHERE task_id = ? AND seq = ?",
            [(task_id, seq) for seq in seqs],
        )


# -------------------------------------------------------------------- 审计

def log_audit(
    db_path: str | Path,
    task_id: str,
    action: str,
    status: str,
    detail: str,
) -> None:
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO audit_logs (task_id, action, status, detail, created_at) VALUES (?, ?, ?, ?, ?)",
            (task_id, action, status, detail, now()),
        )


def list_audit(db_path: str | Path, task_id: str, limit: int = 100) -> list[dict]:
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT action, status, detail, created_at FROM audit_logs "
            "WHERE task_id = ? ORDER BY id LIMIT ?",
            (task_id, limit),
        )
        return [dict(row) for row in rows]
