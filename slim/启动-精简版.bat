@echo off
setlocal
chcp 936 >nul
cd /d "%~dp0"

rem Fallback: if launched from a copied shortcut, resolve to the real install dir
if not exist "autocode\slim2\server.py" (
    if exist "D:\WorkBuddy\2026-11-25-14-25-25\autocode-repo\slim\autocode\slim2\server.py" (
        cd /d "D:\WorkBuddy\2026-11-25-14-25-25\autocode-repo\slim"
    )
)


if not exist "autocode\slim2\server.py" (
    echo [错误] 未找到 autocode\slim2，请确认文件完整。
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [首次运行] 正在创建虚拟环境...
    where py >nul 2>&1
    if not errorlevel 1 (
        py -3 -m venv ".venv"
    ) else (
        python -m venv ".venv"
    )
    if errorlevel 1 (
        echo [失败] 创建虚拟环境失败，请先安装 Python 3.10+。
        pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" -m pip --version >nul 2>&1
if errorlevel 1 (
    echo [首次运行] 虚拟环境缺少 pip，正在自动修复...
    ".venv\Scripts\python.exe" -m ensurepip --upgrade >nul 2>&1
    if errorlevel 1 (
        echo [首次运行] ensurepip 不可用，尝试使用系统 pip 修复...
        where py >nul 2>&1
        if not errorlevel 1 (
            py -3 -m pip --python ".venv\Scripts\python.exe" install --upgrade pip >nul 2>&1
        ) else (
            python -m pip --python ".venv\Scripts\python.exe" install --upgrade pip >nul 2>&1
        )
    )
)

".venv\Scripts\python.exe" -m pip --version >nul 2>&1
if errorlevel 1 (
    echo [错误] 虚拟环境缺少 pip，自动修复失败。请删除 .venv 后重新运行。
    pause
    exit /b 1
)

".venv\Scripts\python.exe" -c "import psutil, pymupdf, docx" >nul 2>&1
if errorlevel 1 (
    echo [首次运行] 正在安装依赖...
    ".venv\Scripts\python.exe" -m pip install -r "requirements-server.txt"
    if errorlevel 1 (
        echo [错误] 依赖安装失败，请检查网络后重试。
        pause
        exit /b 1
    )
)

if not defined AUTOCODE_SLIM2_HOST set AUTOCODE_SLIM2_HOST=127.0.0.1
if not defined AUTOCODE_SLIM2_PORT set AUTOCODE_SLIM2_PORT=8767
if not defined AUTOCODE_SLIM2_ALLOWED_HOSTS set AUTOCODE_SLIM2_ALLOWED_HOSTS=127.0.0.1,localhost

echo.
echo autoCode 精简版（导入 + 生成数据）正在启动...
echo   监听：%AUTOCODE_SLIM2_HOST%:%AUTOCODE_SLIM2_PORT%
echo   首次启动的密码写在 data\slim2-initial-password.txt
echo   数据库：data\slim2.db（与完整版互不影响）
echo.

".venv\Scripts\python.exe" -m autocode.slim2.server
pause
