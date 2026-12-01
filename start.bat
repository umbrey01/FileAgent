@echo off
chcp 65001 >nul
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" start.py %*
) else (
    python start.py %*
)

if errorlevel 1 (
    echo.
    echo 启动失败，按任意键关闭窗口...
    pause >nul
)
