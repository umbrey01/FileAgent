@echo off
rem One-click launcher for FileAgent (Windows).
rem
rem Keep this file ASCII-only with CRLF line endings.
rem cmd.exe parses .bat with the ANSI codepage, so UTF-8 Chinese turns into
rem garbage and can corrupt the following lines. LF-only endings also break
rem parsing. Both produce errors like: "ython.exe" start.py is not recognized.
rem
rem No parenthesized if-blocks on purpose: goto is the most robust form.

cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" goto run_venv
python start.py %*
goto report

:run_venv
".venv\Scripts\python.exe" start.py %*

:report
if not errorlevel 1 goto end
echo.
echo Startup failed. Press any key to close this window...
pause >nul

:end
