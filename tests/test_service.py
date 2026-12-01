"""编排层测试。

不调用真实模型、不移动真实文件：
- 用 monkeypatch 替换 service.generate_plan / service.run_moves
- 每个测试用 tmp_path 下的独立库

所以这些测试跑完 <1 秒，可以在 CI 里随便跑。
"""

import threading
import time

import pytest

from app import service, store


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "test.db"
    store.init_schema(path)
    return path


def wait_status(db, task_id, *expected, timeout=5.0):
    """轮询等任务到达某个状态。后台线程是异步的，测试必须等它。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = store.get_task(db, task_id)
        if task and task["status"] in expected:
            return task
        time.sleep(0.01)
    current = store.get_task(db, task_id)
    raise AssertionError(f"等待超时，当前状态: {current and current['status']}")


FAKE_PLAN = [
    {"src": "a.txt", "dst": "文档/a.txt", "action": "move", "status": "ok"},
    {"src": "b.txt", "dst": "文档/b.txt", "action": "move", "status": "ok"},
    {"src": "c.txt", "dst": "文档/c.txt", "action": "move", "status": "conflict"},
]


def test_create_task_is_pending(db, tmp_path):
    task = service.create_task(db, instruction="整理", root_path=tmp_path, model="m")
    assert task["status"] == service.PENDING
    assert len(task["id"]) == 12


def test_planning_reaches_planned(db, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "generate_plan", lambda *a, **k: FAKE_PLAN)

    task = service.create_task(db, instruction="整理", root_path=tmp_path, model="m")
    assert service.start_planning(db, task["id"], api_key="k") is True

    task = wait_status(db, task["id"], service.PLANNED)
    assert task["stats"] == {"total": 3, "ok": 2, "conflict": 1, "error": 0}
    assert store.count_plan_items(db, task["id"]) == 3
    assert store.count_plan_items(db, task["id"], "ok") == 2


def test_planning_is_idempotent(db, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "generate_plan", lambda *a, **k: FAKE_PLAN)

    task = service.create_task(db, instruction="整理", root_path=tmp_path, model="m")
    assert service.start_planning(db, task["id"], api_key="k") is True
    # 重复提交：第二次拿不到状态转移，不会重复烧 token
    assert service.start_planning(db, task["id"], api_key="k") is False

    wait_status(db, task["id"], service.PLANNED)


def test_planning_failure_marks_failed(db, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("模型超时")

    monkeypatch.setattr(service, "generate_plan", boom)

    task = service.create_task(db, instruction="整理", root_path=tmp_path, model="m")
    service.start_planning(db, task["id"], api_key="k")

    task = wait_status(db, task["id"], service.FAILED)
    assert "模型超时" in task["error"]


def test_execute_requires_planned(db, tmp_path):
    task = service.create_task(db, instruction="整理", root_path=tmp_path, model="m")
    # 还是 pending，不能执行
    assert service.execute(db, task["id"]) is False


def test_execute_reaches_done(db, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "generate_plan", lambda *a, **k: FAKE_PLAN)
    monkeypatch.setattr(
        service, "run_moves",
        lambda root, items, **k: {"total": len(items), "done": len(items), "failed": 0, "interrupted": False},
    )

    task = service.create_task(db, instruction="整理", root_path=tmp_path, model="m")
    service.start_planning(db, task["id"], api_key="k")
    wait_status(db, task["id"], service.PLANNED)

    assert service.execute(db, task["id"]) is True
    task = wait_status(db, task["id"], service.DONE)
    assert task["stats"]["done"] == 2          # 只有 status=ok 的 2 条被执行
    assert task["stats"]["failed"] == 0


def test_execute_is_idempotent(db, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "generate_plan", lambda *a, **k: FAKE_PLAN)
    monkeypatch.setattr(
        service, "run_moves",
        lambda root, items, **k: {"total": 0, "done": 0, "failed": 0, "interrupted": False},
    )

    task = service.create_task(db, instruction="整理", root_path=tmp_path, model="m")
    service.start_planning(db, task["id"], api_key="k")
    wait_status(db, task["id"], service.PLANNED)

    assert service.execute(db, task["id"]) is True
    assert service.execute(db, task["id"]) is False      # 第二次直接被拒

    wait_status(db, task["id"], service.DONE)


def test_cancel_during_planning(db, tmp_path, monkeypatch):
    entered = threading.Event()

    def slow_plan(*a, **k):
        entered.set()
        time.sleep(0.25)
        return FAKE_PLAN

    monkeypatch.setattr(service, "generate_plan", slow_plan)

    task = service.create_task(db, instruction="整理", root_path=tmp_path, model="m")
    service.start_planning(db, task["id"], api_key="k")
    assert entered.wait(2.0), "后台线程没有进入 generate_plan"

    assert service.cancel(db, task["id"]) is True
    task = wait_status(db, task["id"], service.CANCELLED)
    # 取消后不应留下任何计划条目
    assert store.count_plan_items(db, task["id"]) == 0


def test_task_view_counts(db, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "generate_plan", lambda *a, **k: FAKE_PLAN)

    task = service.create_task(db, instruction="整理", root_path=tmp_path, model="m")
    service.start_planning(db, task["id"], api_key="k")
    wait_status(db, task["id"], service.PLANNED)

    view = service.get_task_view(db, task["id"])
    assert view["counts"]["ok"] == 2
    assert view["counts"]["conflict"] == 1
    assert view["counts"]["planned"] == 3
