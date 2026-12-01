# ---------- 阶段 1：构建依赖 ----------
# 这一层只负责把 .venv 装好。它带有 uv 二进制，但不进入最终镜像。
FROM python:3.13-slim AS builder

# uv 是 Astral 出的包管理器，比 pip 快一个数量级，且能严格按 uv.lock 装
COPY --from=ghcr.io/astral-sh/uv:0.9.18 /uv /usr/local/bin/uv

WORKDIR /app

# 容器里跨文件系统硬链接会失败，改成复制模式
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

# 关键：先只拷依赖声明文件。
# Docker 按层缓存，只要 pyproject/uv.lock 没变，这一层就不会重跑 ——
# 改业务代码时不用重新装依赖，构建从几分钟降到几秒。
COPY pyproject.toml uv.lock README.md ./

# --frozen：严格按 uv.lock 装，不允许顺手升级版本（保证可复现）
# --no-dev：跳过 pytest / httpx，运行时不需要
RUN uv sync --frozen --no-dev


# ---------- 阶段 2：运行时 ----------
# 从干净的 slim 开始，只带上阶段产出的 .venv 和源码。
# 编译器、uv、pip 缓存全部留在阶段 1，最终镜像因此小很多。
FROM python:3.13-slim

WORKDIR /app

# 非 root 用户。容器默认以 root 运行，一旦被突破就是宿主级风险；
# 这里降到普通用户，只能写 /app 和 /data。
RUN useradd --create-home --uid 1000 appuser

COPY --from=builder --chown=appuser:appuser /app/.venv /app/.venv
COPY --chown=appuser:appuser app ./app
COPY --chown=appuser:appuser web ./web

# 数据库放在 /data，配合 compose 的卷挂载，容器重建时数据不丢
RUN mkdir -p /data && chown -R appuser:appuser /data

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    AGENT_DB=/data/agent.db

USER appuser

EXPOSE 8000

# 健康检查：Docker 会定期执行这条命令，失败次数超限就把容器标为 unhealthy
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"

# 0.0.0.0 而不是 127.0.0.1：容器内的 127.0.0.1 只有容器自己能访问，
# 必须监听所有网卡，宿主机的端口映射才能把流量转进来。
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]
