"""HTTP 层：把 app.service 暴露成 REST 接口。

这一层只做四件事：
    解析请求 → 校验参数 → 调用 service → 把结果映射成状态码

任何业务判断（状态机、幂等、并发）都不在这里，全部在 service 层。

状态码约定：

    202  请求已接受，工作还在后台进行（创建任务、批准执行）
    200  同步完成（查询、取消）
    400  请求本身合理，但前置条件不满足（root_path 不存在）
    404  任务不存在
    409  当前状态不允许这个操作（没规划就执行、重复执行、已结束还取消）
    422  请求体格式不对（字段缺失、指令为空）—— Pydantic 自动处理
    503  依赖不可用（数据库打不开）—— /health 用
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import service, store

# 静态页面目录。用 __file__ 推导，避免依赖启动时的工作目录。
WEB_DIR = Path(__file__).resolve().parent.parent / "web" / "static"


def get_db() -> str:
    """数据库路径。

    做成依赖而不是模块常量，是为了让测试能用 dependency_overrides 换掉它。
    生产环境用环境变量 AGENT_DB 指向挂载卷。
    """
    return os.environ.get("AGENT_DB", "agent.db")


def _public_base() -> str:
    """拼出用户真正应该在浏览器里打开的地址。

    为什么不能直接用 uvicorn 打印的地址：
    - uvicorn 说 `0.0.0.0:8000`，那是"监听所有网卡"，不是可访问地址
    - 容器内看到的端口永远是 8000，而宿主机可能映射成 8001

    所以外部地址由环境变量显式提供：
        PUBLIC_URL   完整地址，优先级最高（如 https://fileagent.example.com）
        PUBLIC_PORT  宿主机端口（配合 PUBLIC_HOST，默认 127.0.0.1:8000）
    """
    explicit = os.environ.get("PUBLIC_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")

    host = os.environ.get("PUBLIC_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = os.environ.get("PUBLIC_PORT", "8000").strip() or "8000"
    return f"http://{host}:{port}"


def _print_banner() -> None:
    # 测试里每次进入 lifespan 都会打印一遍，太吵。用环境变量关掉，
    # 而不是靠 "if 'pytest' in sys.modules" 这种隐式判断。
    if os.environ.get("FILEAGENT_QUIET", "").strip().lower() in ("1", "true", "yes"):
        return

    base = _public_base()
    bar = "=" * 56
    # 用 print 而不是 logging：这行是给"人"看的，不该带时间戳和日志级别
    print(
        f"\n{bar}\n"
        f"  FileAgent 已启动\n"
        f"\n"
        f"  浏览器打开   {base}/\n"
        f"  接口文档     {base}/docs\n"
        f"  健康检查     {base}/health\n"
        f"\n"
        f"  数据库       {get_db()}\n"
        f"{bar}\n",
        flush=True,
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """服务启动时建表，保证第一个请求到达前表已经存在。"""
    store.init_schema(get_db())
    _print_banner()
    yield


app = FastAPI(
    title="FileAgent API",
    version="0.2.0",
    description="用自然语言整理本地文件：模型只出计划，人批准后代码才动盘",
    lifespan=lifespan,
)


class CreateTaskBody(BaseModel):
    instruction: str = Field(min_length=1, max_length=2000, description="自然语言指令")
    root_path: str = Field(min_length=1, description="要整理的根目录（绝对路径）")
    model: str = Field(default="deepseek-chat", min_length=1)
    # 只用于本次任务的模型调用，不落库、不进日志、不回显。
    # 留空则回退到服务端环境变量 DEEPSEEK_API_KEY。
    api_key: str | None = Field(default=None, max_length=200, description="可选，仅本次任务使用")


# ------------------------------------------------------------------ 健康检查

@app.get("/health")
def health(db: str = Depends(get_db)) -> dict:
    try:
        store.init_schema(db)
    except Exception as exc:
        # 依赖不可用要返回 503，而不是 500 —— 让负载均衡知道这台机器暂时不该接流量
        raise HTTPException(status_code=503, detail=f"数据库不可用: {exc}") from exc
    return {
        "status": "ok",
        "db": db,
        # 只暴露"有没有配"，绝不回显 key 本身
        "key_configured": bool(os.environ.get("DEEPSEEK_API_KEY", "").strip()),
    }


# -------------------------------------------------------------------- 任务

@app.post("/api/tasks", status_code=202)
def create_task(body: CreateTaskBody, db: str = Depends(get_db)) -> dict:
    root = Path(body.root_path).expanduser()
    if not root.is_dir():
        raise HTTPException(status_code=400, detail=f"root_path 不是已存在的目录: {body.root_path}")

    task = service.create_task(
        db, instruction=body.instruction, root_path=root, model=body.model
    )
    # 浏览器传来的 key 只交给后台线程使用；空字符串视作"未提供"，回退到环境变量
    key = (body.api_key or "").strip() or None
    service.start_planning(db, task["id"], api_key=key)
    return {"task_id": task["id"], "status": service.PLANNING}


@app.get("/api/tasks/{task_id}")
def get_task(task_id: str, db: str = Depends(get_db)) -> dict:
    task = service.get_task_view(db, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@app.get("/api/tasks/{task_id}/items")
def list_items(
    task_id: str,
    status: str | None = Query(default=None, description="按 ok / conflict / error 过滤"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
    db: str = Depends(get_db),
) -> dict:
    if store.get_task(db, task_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")

    items = store.list_plan_items(db, task_id, status=status, offset=offset, limit=limit)
    return {
        "total": store.count_plan_items(db, task_id, status),
        "offset": offset,
        "limit": limit,
        "items": items,
    }


@app.post("/api/tasks/{task_id}/execute", status_code=202)
def execute_task(task_id: str, db: str = Depends(get_db)) -> dict:
    task = service.get_task_view(db, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task["status"] != service.PLANNED:
        raise HTTPException(
            status_code=409,
            detail=f"当前状态 {task['status']}，只有 {service.PLANNED} 可以执行",
        )

    # 上面检查完到下面执行之间仍可能被别的请求抢走，
    # 所以还要看 execute() 的返回值 —— 这是第二道防线。
    if not service.execute(db, task_id):
        raise HTTPException(status_code=409, detail="状态已变化，请刷新后重试")

    return {"task_id": task_id, "status": service.EXECUTING}


@app.post("/api/tasks/{task_id}/cancel")
def cancel_task(task_id: str, db: str = Depends(get_db)) -> dict:
    task = store.get_task(db, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task["status"] not in service.CANCELLABLE:
        raise HTTPException(
            status_code=409,
            detail=f"当前状态 {task['status']} 不可取消",
        )

    service.cancel(db, task_id)
    return {"task_id": task_id, "status": service.CANCELLED}


# -------------------------------------------------------------------- 静态页

# 注意：mount 必须放在所有路由之后注册。
# Starlette 按注册顺序匹配，先注册的路由优先；如果把 mount("/") 放前面，
# 它会吞掉所有请求，包括 /api/*。
if WEB_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    page = WEB_DIR / "index.html"
    if not page.exists():
        raise HTTPException(status_code=404, detail="前端页面不存在")
    return FileResponse(page)
