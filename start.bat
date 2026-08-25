@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem 个人全知Agent 一键启动（Windows）
rem 用法: 双击本文件，或命令行 start.bat [端口]（默认 8000）
rem       set NO_PROACTIVE=1 后运行可只起 Web 服务

set PORT=%1
if "%PORT%"=="" set PORT=8000

rem ---- 1) 选 Python：OpenHarness venv 优先 ----
set PY=
if exist "OpenHarness\.venv\Scripts\python.exe" set PY=OpenHarness\.venv\Scripts\python.exe
if not defined PY (
  where python >nul 2>nul && set PY=python
)
if not defined PY (
  echo [ohmo] 未找到 Python。请安装 Python 3.10+ 并勾选 "Add to PATH" 后重试。
  pause
  exit /b 1
)

"%PY%" -c "import fastapi, uvicorn" >nul 2>nul
if errorlevel 1 (
  echo [ohmo] 缺少依赖，正在安装 backend/requirements.txt ...
  "%PY%" -m pip install -q -r backend/requirements.txt
  if errorlevel 1 (
    echo [ohmo] 安装失败，请手动执行: "%PY%" -m pip install -r backend/requirements.txt
    pause
    exit /b 1
  )
)
echo [ohmo] 解释器: %PY%

rem ---- 2) 主动性关怀守护（独立最小化窗口，关窗即停）----
if not defined NO_PROACTIVE (
  echo [ohmo] 主动性关怀守护启动中（独立窗口）...
  start "ohmo-proactive" /min cmd /c "chcp 65001 >nul & ""%PY%"" backend\proactive.py --daemon & pause"
)

rem ---- 3) 打开浏览器 + 前台启动 Web 服务 ----
timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:%PORT%/"
echo [ohmo] Web 服务: http://127.0.0.1:%PORT/  （关闭本窗口即停止服务）
"%PY%" backend\server.py --port %PORT%
pause
