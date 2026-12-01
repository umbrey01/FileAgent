"""HTTP 层测试。

用 FastAPI 的 TestClient：不启动真服务器，但走完整的请求/响应链路
（包括 Pydantic 校验、状态码、lifespan 建表）。

数据库用 tmp_path 下的临时文件，靠环境变量 AGENT_DB 注入。
模型调用和文件移动都用 monkeypatch 换掉，所以不花钱、不碰磁盘。
"""

import threading
import time

import pytest
from fastapi.testclient import TestClient

from app import service
from app.api import _public_base, app

FAKE_PLAN = [
    {"src": "a.txt", "dst": "文档/a.txt", "action": "move", "status": "ok"},
    {"src": "b.txt", "dst": "文档/b.txt", "action": "move", "status": "ok"},
    {"src": "c.txt", "dst": "文档/c.txt", "action": "move", "status": "conflict"},
]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    # 每个测试一个独立库，避免互相污染
    monkeypatch.setenv("AGENT_DB", str(tmp_path / "api.db"))
    # 关掉启动横幅，否则 49 个测试会打印 49 遍
    monkeypatch.setenv("FILEAGENT_QUIET", "1")
    with TestClient(app) as c:        # with 会触发 lifespan（建表）
        yield c


@pytest.fixture()
def fast_plan(monkeypatch):
    monkeypatch.setattr(service, "generate_plan", lambda *a, **k: FAKE_PLAN)


def body(root_path, **kw):
    payload = {"instruction": "整理下载目录", "root_path": str(root_path), "model": "deepseek-chat"}
    payload.update(kw)
    return payload


def wait_status(client, task_id, expected, timeout=5.0):
    deadline = time.time() + timeout
    current = None
    while time.time() < deadline:
        resp = client.get(f"/api/tasks/{task_id}")
        assert resp.status_code == 200
        current = resp.json()["status"]
        if current == expected:
            return resp.json()
        time.sleep(0.01)
    raise AssertionError(f"等待 {expected} 超时，当前 {current}")


# ------------------------------------------------------------------ 健康检查

def test_health_ok(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


# -------------------------------------------------------------------- 创建

def test_create_task_returns_202_then_plans(client, tmp_path, fast_plan):
    resp = client.post("/api/tasks", json=body(tmp_path))
    assert resp.status_code == 202                       # 不是 200：工作还在后台
    payload = resp.json()
    assert payload["status"] == "planning"

    task = wait_status(client, payload["task_id"], "planned")
    assert task["stats"] == {"total": 3, "ok": 2, "conflict": 1, "error": 0}
    assert task["counts"]["ok"] == 2


def test_create_rejects_missing_dir(client, tmp_path):
    resp = client.post("/api/tasks", json=body(tmp_path / "不存在"))
    assert resp.status_code == 400                       # 前置条件不满足


def test_create_rejects_empty_instruction(client, tmp_path):
    resp = client.post("/api/tasks", json=body(tmp_path, instruction=""))
    assert resp.status_code == 422                       # Pydantic 校验


def test_get_unknown_task_returns_404(client):
    assert client.get("/api/tasks/nope").status_code == 404


# -------------------------------------------------------------------- 条目

def test_items_pagination(client, tmp_path, fast_plan):
    task_id = client.post("/api/tasks", json=body(tmp_path)).json()["task_id"]
    wait_status(client, task_id, "planned")

    resp = client.get(f"/api/tasks/{task_id}/items", params={"limit": 2, "offset": 0})
    payload = resp.json()
    assert payload["total"] == 3
    assert len(payload["items"]) == 2

    resp = client.get(f"/api/tasks/{task_id}/items", params={"status": "conflict"})
    assert resp.json()["total"] == 1
    assert resp.json()["items"][0]["src"] == "c.txt"


# -------------------------------------------------------------------- 执行

def test_execute_before_planned_returns_409(client, tmp_path, monkeypatch):
    gate = threading.Event()

    def blocked_plan(*a, **k):
        gate.wait(2.0)
        return FAKE_PLAN

    monkeypatch.setattr(service, "generate_plan", blocked_plan)

    task_id = client.post("/api/tasks", json=body(tmp_path)).json()["task_id"]
    assert client.get(f"/api/tasks/{task_id}").json()["status"] == "planning"

    resp = client.post(f"/api/tasks/{task_id}/execute")
    assert resp.status_code == 409                       # 还没规划完，不能执行
    assert "planned" in resp.json()["detail"]

    gate.set()                                           # 放行，别把线程池堵住
    wait_status(client, task_id, "planned")


def test_execute_after_planned_reaches_done(client, tmp_path, fast_plan, monkeypatch):
    monkeypatch.setattr(
        service, "run_moves",
        lambda root, items, **k: {"total": len(items), "done": len(items), "failed": 0, "interrupted": False},
    )

    task_id = client.post("/api/tasks", json=body(tmp_path)).json()["task_id"]
    wait_status(client, task_id, "planned")

    resp = client.post(f"/api/tasks/{task_id}/execute")
    assert resp.status_code == 202
    assert resp.json()["status"] == "executing"

    task = wait_status(client, task_id, "done")
    assert task["stats"]["done"] == 2                    # 只执行 status=ok 的两条


def test_execute_twice_returns_409(client, tmp_path, fast_plan, monkeypatch):
    monkeypatch.setattr(
        service, "run_moves",
        lambda root, items, **k: {"total": 0, "done": 0, "failed": 0, "interrupted": False},
    )

    task_id = client.post("/api/tasks", json=body(tmp_path)).json()["task_id"]
    wait_status(client, task_id, "planned")

    assert client.post(f"/api/tasks/{task_id}/execute").status_code == 202
    assert client.post(f"/api/tasks/{task_id}/execute").status_code == 409

    wait_status(client, task_id, "done")


# -------------------------------------------------------------------- 取消

def test_cancel_during_planning(client, tmp_path, monkeypatch):
    entered = threading.Event()

    def slow_plan(*a, **k):
        entered.set()
        time.sleep(0.25)
        return FAKE_PLAN

    monkeypatch.setattr(service, "generate_plan", slow_plan)

    task_id = client.post("/api/tasks", json=body(tmp_path)).json()["task_id"]
    assert entered.wait(2.0)

    resp = client.post(f"/api/tasks/{task_id}/cancel")
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"

    wait_status(client, task_id, "cancelled")
    # 取消后不应留下计划条目
    assert client.get(f"/api/tasks/{task_id}/items").json()["total"] == 0


def test_cancel_finished_task_returns_409(client, tmp_path, fast_plan, monkeypatch):
    monkeypatch.setattr(
        service, "run_moves",
        lambda root, items, **k: {"total": 0, "done": 0, "failed": 0, "interrupted": False},
    )

    task_id = client.post("/api/tasks", json=body(tmp_path)).json()["task_id"]
    wait_status(client, task_id, "planned")
    client.post(f"/api/tasks/{task_id}/execute")
    wait_status(client, task_id, "done")

    assert client.post(f"/api/tasks/{task_id}/cancel").status_code == 409


# ---------------------------------------------------------------- API Key 处理

def test_api_key_is_forwarded_to_model(client, tmp_path, monkeypatch):
    captured = {}

    def spy(root, instruction, api_key, base_url, model_name):
        captured["key"] = api_key
        return FAKE_PLAN

    monkeypatch.setattr(service, "generate_plan", spy)

    task_id = client.post(
        "/api/tasks", json=body(tmp_path, api_key="sk-from-browser")
    ).json()["task_id"]
    wait_status(client, task_id, "planned")

    assert captured["key"] == "sk-from-browser"


def test_empty_api_key_falls_back_to_env(client, tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-from-env")
    captured = {}

    def spy(root, instruction, api_key, base_url, model_name):
        captured["key"] = api_key
        return FAKE_PLAN

    monkeypatch.setattr(service, "generate_plan", spy)

    task_id = client.post(
        "/api/tasks", json=body(tmp_path, api_key="")
    ).json()["task_id"]
    wait_status(client, task_id, "planned")

    assert captured["key"] == "sk-from-env"


def test_api_key_is_never_persisted(client, tmp_path, monkeypatch):
    """浏览器传来的 key 不能出现在数据库的任何一张表里。"""
    import os
    import sqlite3

    monkeypatch.setattr(service, "generate_plan", lambda *a, **k: FAKE_PLAN)

    secret = "sk-should-never-be-stored"
    task_id = client.post("/api/tasks", json=body(tmp_path, api_key=secret)).json()["task_id"]
    wait_status(client, task_id, "planned")

    db_path = os.environ["AGENT_DB"]
    conn = sqlite3.connect(db_path)
    try:
        dumped = []
        for table in ("tasks", "plan_items", "audit_logs"):
            for row in conn.execute(f"SELECT * FROM {table}"):
                dumped.append("|".join("" if v is None else str(v) for v in row))
    finally:
        conn.close()

    assert secret not in "\n".join(dumped)


# ------------------------------------------------------------ 启动横幅地址

def test_public_base_defaults(monkeypatch):
    for var in ("PUBLIC_URL", "PUBLIC_HOST", "PUBLIC_PORT"):
        monkeypatch.delenv(var, raising=False)
    assert _public_base() == "http://127.0.0.1:8000"


def test_public_base_follows_host_port(monkeypatch):
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    monkeypatch.setenv("PUBLIC_HOST", "192.168.1.10")
    monkeypatch.setenv("PUBLIC_PORT", "8001")
    assert _public_base() == "http://192.168.1.10:8001"


def test_public_url_takes_precedence(monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "https://files.example.com/")
    monkeypatch.setenv("PUBLIC_PORT", "9999")
    assert _public_base() == "https://files.example.com"
