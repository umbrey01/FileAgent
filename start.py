"""一键启动 FileAgent。

    python start.py                  自动选择最快的可用方式
    python start.py --docker         强制用容器（可复现，首次要构建）
    python start.py --local          强制本地运行
    python start.py --port 8001      换端口
    python start.py --no-browser     不自动打开浏览器

它做的事：
    1. 判断用哪种方式启动（本地虚拟环境优先，因为它启动快）
    2. 起服务
    3. 轮询 /health，等真正就绪（而不是"进程起来了就当好了"）
    4. 打开浏览器
    5. 把该访问的地址打印出来

为什么值得有这个脚本：
    uvicorn 只会说「监听 0.0.0.0:8000」，那不是能打开的地址；
    docker compose up -d 更是一句话都不打印。
    使用者不该需要先理解 Docker、虚拟环境、端口映射才能看到界面。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_PORT = 8000


def say(msg: str = "") -> None:
    print(msg, flush=True)


def venv_python() -> Path | None:
    """找到项目虚拟环境里的解释器，找不到返回 None。"""
    candidates = [
        ROOT / ".venv" / "Scripts" / "python.exe",   # Windows
        ROOT / ".venv" / "bin" / "python",           # Linux / macOS
    ]
    for path in candidates:
        if path.exists():
            return path
    return None


def can_import(python: Path, module: str) -> bool:
    """探测依赖是否真的装好了。只检查 import，不启动服务。"""
    try:
        result = subprocess.run(
            [str(python), "-c", f"import {module}"],
            capture_output=True,
            timeout=30,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        result = subprocess.run(
            ["docker", "info"], capture_output=True, timeout=20
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_local_env() -> Path | None:
    """确保本地虚拟环境可用；必要时自动执行一次 uv sync。

    为什么需要它：仓库里不包含 .venv（已 gitignore），所以任何人第一次
    下载 zip 或 clone 之后，本地环境都是空的。如果只打印「请执行 uv sync」，
    一键启动器就变成了「一键告诉你还差一步」——那还不如把它做完。

    返回可用的解释器路径；uv 不存在或同步失败时返回 None。
    """
    python = venv_python()
    if python and can_import(python, "fastapi"):
        return python

    uv = shutil.which("uv")
    if uv is None:
        say("[x] 没有 .venv，也没有找到 uv。二选一：")
        say("      装 uv     https://docs.astral.sh/uv/getting-started/installation/")
        say("      或启容器  安装并启动 Docker Desktop，然后重跑本脚本")
        return None

    say("[i] 首次运行：没有虚拟环境，自动执行 uv sync（约 30–60 秒）…")
    result = subprocess.run([uv, "sync"], cwd=str(ROOT))
    if result.returncode != 0:
        say("[x] uv sync 失败，请检查上方报错（常见原因：网络、Python 版本 < 3.13）")
        return None

    python = venv_python()
    if python and can_import(python, "fastapi"):
        say("[i] 环境就绪")
        return python

    say("[x] uv sync 完成，但虚拟环境里仍缺 fastapi")
    return None


def wait_healthy(port: int, timeout: float) -> bool:
    """轮询 /health，直到服务真的能响应。

    「进程起来了」不等于「服务能用了」——数据库要建表，导入要时间。
    多等这两秒，能省掉用户"打开是白屏"的困惑。
    """
    url = f"http://127.0.0.1:{port}/health"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.5)
    return False


def open_browser(port: int, enabled: bool) -> None:
    if not enabled:
        return
    try:
        webbrowser.open(f"http://127.0.0.1:{port}/")
    except Exception:
        pass          # 无桌面环境时会失败，不影响服务本身


def start_local(port: int, browser: bool) -> int:
    python = venv_python()
    if python is None:
        say("[x] 没找到 .venv。先在项目根目录执行：")
        say("      uv sync")
        say("    或  python -m venv .venv && .venv\\Scripts\\pip install -e .")
        return 1

    if not can_import(python, "fastapi"):
        say("[x] 虚拟环境里缺依赖（fastapi）。执行：")
        say("      uv sync")
        return 1

    say(f"[1/3] 本地启动（{python.relative_to(ROOT)}），端口 {port}")

    env = os.environ.copy()
    env["PUBLIC_PORT"] = str(port)
    proc = subprocess.Popen(
        [str(python), "-m", "app.server", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
    )

    say("[2/3] 等待服务就绪…")
    if not wait_healthy(port, timeout=40):
        say("[x] 40 秒内没有通过健康检查，下面是进程输出：")
        proc.terminate()
        return 1

    say("[3/3] 已就绪")
    say()
    say(f"    浏览器打开  http://127.0.0.1:{port}/")
    say(f"    接口文档    http://127.0.0.1:{port}/docs")
    say()
    say("    按 Ctrl+C 停止")
    open_browser(port, browser)

    try:
        proc.wait()
    except KeyboardInterrupt:
        say()
        say("正在停止…")
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    return 0


def start_docker(port: int, browser: bool) -> int:
    say(f"[1/3] 容器启动（首次需要构建镜像，约 1–3 分钟），端口 {port}")

    env = os.environ.copy()
    env["FILEAGENT_PORT"] = str(port)
    result = subprocess.run(
        ["docker", "compose", "up", "-d", "--build"],
        cwd=str(ROOT),
        env=env,
    )
    if result.returncode != 0:
        say("[x] docker compose 失败，上面是错误输出")
        return result.returncode

    say("[2/3] 等待服务就绪…")
    if not wait_healthy(port, timeout=180):
        say("[x] 超时。看日志：docker compose logs api")
        return 1

    say("[3/3] 已就绪")
    say()
    say(f"    浏览器打开  http://127.0.0.1:{port}/")
    say(f"    接口文档    http://127.0.0.1:{port}/docs")
    say()
    say("    看日志  docker compose logs -f api")
    say("    停止    docker compose down")
    open_browser(port, browser)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python start.py",
        description="一键启动 FileAgent（自动选择本地或容器）",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--local", action="store_true", help="强制本地运行")
    mode.add_argument("--docker", action="store_true", help="强制容器运行")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"端口，默认 {DEFAULT_PORT}")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args(argv)

    os.chdir(ROOT)
    browser = not args.no_browser

    if args.docker:
        return start_docker(args.port, browser)
    if args.local:
        if ensure_local_env() is None:
            return 1
        return start_local(args.port, browser)

    # 自动：本地优先（启动快），本地不可用再试容器
    # ensure_local_env 会按需自动 uv sync，所以全新下载的目录也能直接跑起来
    if ensure_local_env() is not None:
        return start_local(args.port, browser)

    say("[i] 本地环境不可用，尝试容器")
    if docker_available():
        return start_docker(args.port, browser)

    say("[x] 两条路都不通：")
    say("    · 本地：装 uv 后重跑本脚本，它会自动 uv sync")
    say("    · 容器：安装并启动 Docker Desktop 后重跑本脚本")
    return 1


if __name__ == "__main__":
    sys.exit(main())
