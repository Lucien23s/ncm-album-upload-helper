@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ==========================================
echo   网易云音乐专辑上传助手 - 一键启动
echo ==========================================

if not exist ".venv" (
    echo [1/3] 首次运行，正在创建 Python 虚拟环境...
    python -m venv .venv
)

call .venv\Scripts\activate.bat

echo [2/3] 检查并安装依赖...
pip install -r requirements.txt -q

echo [3/3] 启动本地服务并打开操作台...
start "" http://127.0.0.1:8765
python -m uvicorn app.main:app --host 127.0.0.1 --port 8765
pause
