"""Web 服务启动器。

    python -m app.server              # 默认 127.0.0.1:8000
    python -m app.server --port 8001  # 换端口
    python -m app.server --reload     # 开发模式，改代码自动重启

为什么不直接 `uvicorn app.api:app`：
    uvicorn 只知道"监听 0.0.0.0:8000"，但 0.0.0.0 不是能打开的地址，
    而且应用本身拿不到 uvicorn 的 --port 参数，启动横幅就会说错端口。

这里先解析端口，把它同步进 PUBLIC_HOST / PUBLIC_PORT，
再交给 uvicorn —— 横幅显示的地址永远是用户实际该访问的那个。
"""

from __future__ import annotations

import argparse
import os


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m app.server",
        description="启动 FileAgent 的 Web 服务",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，容器内应为 0.0.0.0")
    parser.add_argument("--port", type=int, default=8000, help="监听端口")
    parser.add_argument("--reload", action="store_true", help="开发模式：改代码自动重启")
    args = parser.parse_args(argv)

    # 用 setdefault：如果部署环境已经显式配了（比如容器里 PUBLIC_PORT=8001），就不覆盖
    os.environ.setdefault("PUBLIC_HOST", args.host)
    os.environ.setdefault("PUBLIC_PORT", str(args.port))

    import uvicorn  # 延迟导入：--help 时不必加载整个 Web 栈

    uvicorn.run(
        "app.api:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
    )


if __name__ == "__main__":
    main()
