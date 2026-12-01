"""存储层测试。

重点验证三件事：
1. 状态转移的语义（合法 / 非法 / 重复）
2. 分页与过滤（321 条计划不可能一次返回）
3. 建表幂等（重复启动不报错）

全部使用 tmp_path 下的临时库，不碰真实的 agent.db。
"""

import pytest

from app import store


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "test.db"
    store.init_schema(path)
    return path


def new_task(db, task_id="t-1"):
    return store.create_task(
        db,
        task_id=task_id,
        instruction="整理下载目录",
        root_path="/tmp/data",
        model="deepseek-chat",
    )


def test_init_schema_is_idempotent(tmp_path):
    path = tmp_path / "x.db"
    store.init_schema(path)
    store.init_schema(path)          # 第二次不应抛错
    assert path.exists()


def test_create_and_get_task(db):
    task = new_task(db)
    assert task["id"] == "t-1"
    assert task["status"] == "pending"
    assert task["stats"] == {}       # 存的是 JSON 字符串，读出来已是 dict
    assert store.get_task(db, "不存在") is None


def test_transition_succeeds(db):
    new_task(db)
    assert store.transition(db, "t-1", "pending", "planning") is True
    assert store.get_task(db, "t-1")["status"] == "planning"


def test_transition_rejects_wrong_state(db):
    new_task(db)
    # 当前是 pending，不允许直接跳到 executing
    assert store.transition(db, "t-1", "planned", "executing") is False
    assert store.get_task(db, "t-1")["status"] == "pending"


def test_transition_is_idempotent(db):
    new_task(db)
    assert store.transition(db, "t-1", "pending", "planning") is True
    # 同一个请求重复到达：第二次拿不到
    assert store.transition(db, "t-1", "pending", "planning") is False


def test_transition_writes_extra_fields(db):
    new_task(db)
    store.transition(db, "t-1", "pending", "failed", error="模型超时")
    assert store.get_task(db, "t-1")["error"] == "模型超时"


def test_transition_rejects_unknown_column(db):
    new_task(db)
    # 列名白名单：防止调用方拼出任意列名的 SQL
    with pytest.raises(ValueError):
        store.transition(db, "t-1", "pending", "planning", password="x")


def test_save_items_and_paginate(db):
    new_task(db)
    items = [{"src": f"{i}.txt", "dst": f"out/{i}.txt", "status": "ok"} for i in range(120)]
    assert store.save_plan_items(db, "t-1", items) == 120
    assert store.count_plan_items(db, "t-1") == 120

    page = store.list_plan_items(db, "t-1", offset=100, limit=50)
    assert len(page) == 20                     # 只剩最后 20 条
    assert page[0]["src"] == "100.txt"         # 顺序按 seq


def test_filter_items_by_status(db):
    new_task(db)
    store.save_plan_items(db, "t-1", [
        {"src": "a", "dst": "x", "status": "ok"},
        {"src": "b", "dst": "y", "status": "conflict"},
        {"src": "c", "dst": "z", "status": "error"},
    ])
    assert store.count_plan_items(db, "t-1", status="conflict") == 1
    assert store.list_plan_items(db, "t-1", status="ok")[0]["src"] == "a"


def test_mark_items_executed(db):
    new_task(db)
    store.save_plan_items(db, "t-1", [{"src": "a", "dst": "x"}, {"src": "b", "dst": "y"}])
    store.mark_items_executed(db, "t-1", [0])

    rows = store.list_plan_items(db, "t-1")
    assert rows[0]["executed"] == 1
    assert rows[1]["executed"] == 0


def test_audit_log(db):
    new_task(db)
    store.log_audit(db, "t-1", "Agent启动", "开始", "指令: 整理下载目录")
    logs = store.list_audit(db, "t-1")
    assert len(logs) == 1
    assert logs[0]["action"] == "Agent启动"
