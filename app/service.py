"""编排层：把「一次整理任务」的全过程串起来，与界面无关。

这一层是本次服务化改造的核心。它负责：

1. 任务状态机
   pending → planning → planned → executing → done
              ↓            ↓            ↓
           failed      cancelled     cancelled

2. 后台执行
   规划要调模型（10~30 秒），执行要移动 321 个文件（数秒）。
   两者都不能占着 HTTP 请求线程，所以丢进线程池。

3. 幂等
   重复 POST /execute 不会执行两次 —— 靠 store.transition() 的 CAS 保证。

4. 取消
   内存里放一个 threading.Event 通知后台尽快退出，
   同时把数据库状态改成 cancelled，让前端立刻看到。

设计原则：这一层不 import 任何 Web 框架，也不 import tkinter。
所以 HTTP 和 Tkinter 都能调它，测试也能直接调它。
"""

from __future__ import annotations

import os
import threading
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app import store
from app.agent import generate_plan
from app.executor import run_moves

# ---- 状态常量（业务语义，与数据库无关） ----
PENDING = "pending"
PLANNING = "planning"
PLANNED = "planned"
EXECUTING = "executing"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"

# 可以被取消的状态
CANCELLABLE = {PENDING, PLANNING, PLANNED, EXECUTING}

DEFAULT_BASE_URL = "https://api.deepseek.com"

# 线程池：最多 2 个任务同时跑。
# 上限不是为了省资源，是为了保护被整理的那个磁盘 ——
# 同时跑三五个「移动 300 个文件」的任务，机械盘会被拖垮。
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="task")

# task_id -> 取消信号。用 Event 而不是布尔量，因为 Event 可以跨线程安全地等待。
_cancel_flags: dict[str, threading.Event] = {}
_flags_lock = threading.Lock()


def _flag(task_id: str) -> threading.Event:
    with _flags_lock:
        return _cancel_flags.setdefault(task_id, threading.Event())


def shutdown(wait: bool = True) -> None:
    """关闭线程池。测试结束时调用，避免进程挂住。"""
    _pool.shutdown(wait=wait)


# ------------------------------------------------------------------ 入口

def create_task(
    db: str | Path,
    *,
    instruction: str,
    root_path: str | Path,
    model: str,
) -> dict:
    """只建任务，不启动。调用方随后调 start_planning()。"""
    task_id = uuid.uuid4().hex[:12]
    return store.create_task(
        db,
        task_id=task_id,
        instruction=instruction,
        root_path=str(root_path),
        model=model,
    )


def start_planning(
    db: str | Path,
    task_id: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
) -> bool:
    """把任务从 pending 推进到 planning，并在后台开始规划。

    返回 False 表示任务不在 pending 状态（已经规划过、或不存在）。
    这就是幂等的第一道闸：重复提交不会重复烧 token。
    """
    if not store.transition(db, task_id, PENDING, PLANNING):
        return False

    task = store.get_task(db, task_id)
    if task is None:                      # 理论上不会发生
        return False

    event = _flag(task_id)
    event.clear()
    _pool.submit(_run_planning, db, task, api_key, base_url, event)
    return True


def execute(db: str | Path, task_id: str) -> bool:
    """把任务从 planned 推进到 executing，并在后台开始移动文件。

    只有 planned 状态才能执行 —— 这保证了「没规划就没得执行」，
    也保证了重复点击「批准」不会被移动两次。
    """
    if not store.transition(db, task_id, PLANNED, EXECUTING):
        return False

    task = store.get_task(db, task_id)
    if task is None:
        return False

    event = _flag(task_id)
    event.clear()
    _pool.submit(_run_execution, db, task, event)
    return True


def cancel(db: str | Path, task_id: str) -> bool:
    """取消任务。

    两件事同时做：
    - 置 Event，让后台线程在处理下一个文件前退出
    - 改数据库状态，让前端立刻看到 cancelled
    """
    task = store.get_task(db, task_id)
    if task is None or task["status"] not in CANCELLABLE:
        return False

    _flag(task_id).set()
    return store.transition(db, task_id, task["status"], CANCELLED)


# ------------------------------------------------------------------ 查询

def get_task_view(db: str | Path, task_id: str) -> dict | None:
    """给前端看的任务视图：任务字段 + 各状态条目数。"""
    task = store.get_task(db, task_id)
    if task is None:
        return None
    task["counts"] = {
        "ok": store.count_plan_items(db, task_id, "ok"),
        "conflict": store.count_plan_items(db, task_id, "conflict"),
        "error": store.count_plan_items(db, task_id, "error"),
        "planned": store.count_plan_items(db, task_id),
    }
    return task


# ------------------------------------------------------------- 后台工作体

def _run_planning(
    db: str | Path,
    task: dict,
    api_key: str | None,
    base_url: str | None,
    event: threading.Event,
) -> None:
    task_id = task["id"]
    try:
        if event.is_set():
            store.transition(db, task_id, PLANNING, CANCELLED)
            return

        key = api_key or os.environ.get("DEEPSEEK_API_KEY", "")
        plan = generate_plan(
            Path(task["root_path"]),
            task["instruction"],
            key,
            base_url or DEFAULT_BASE_URL,
            task["model"],
        )

        # 规划期间被取消：不落库，直接标记取消
        if event.is_set():
            store.transition(db, task_id, PLANNING, CANCELLED)
            return

        store.save_plan_items(db, task_id, plan)
        store.transition(db, task_id, PLANNING, PLANNED, stats=_plan_stats(plan))

    except Exception as exc:                      # 任何失败都要落到 failed，不能沉默
        store.transition(
            db, task_id, PLANNING, FAILED,
            error=f"{type(exc).__name__}: {exc}",
        )


def _run_execution(
    db: str | Path,
    task: dict,
    event: threading.Event,
) -> None:
    task_id = task["id"]
    try:
        items = store.list_plan_items(db, task_id, status="ok", limit=100_000)
        result = run_moves(
            Path(task["root_path"]),
            items,
            should_continue=lambda: not event.is_set(),
        )

        stats = dict(task.get("stats") or {})
        stats.update({"done": result["done"], "failed": result["failed"]})

        end = CANCELLED if result["interrupted"] or event.is_set() else DONE
        store.transition(db, task_id, EXECUTING, end, stats=stats)

    except Exception as exc:
        store.transition(
            db, task_id, EXECUTING, FAILED,
            error=f"{type(exc).__name__}: {exc}",
        )


def _plan_stats(plan: list[dict]) -> dict:
    counter = Counter(str(item.get("status", "ok")) for item in plan)
    return {
        "total": len(plan),
        "ok": counter.get("ok", 0),
        "conflict": counter.get("conflict", 0),
        "error": counter.get("error", 0),
    }
