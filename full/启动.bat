@echo off
setlocal
chcp 936 >nul
cd /d "%~dp0"

if not exist "%~dp0autocode\desktop\app.py" (
    echo [错误] 未找到 autocode 桌面版，请确认下载完整。
    if not defined AUTOCODE_SILENT pause
    exit /b 1
)

if not exist "%~dp0.venv\Scripts\python.exe" (
    echo [首次运行] 正在创建虚拟环境...
    where py >nul 2>&1
    if not errorlevel 1 (
        py -3 -m venv "%~dp0.venv"
    ) else (
        python -m venv "%~dp0.venv"
    )
    if errorlevel 1 (
        echo [错误] 创建虚拟环境失败。请先安装 Python 3.10+ 并加入 PATH。
        if not defined AUTOCODE_SILENT pause
        exit /b 1
    )
)

"%~dp0.venv\Scripts\python.exe" -m pip --version >nul 2>&1
if errorlevel 1 (
    echo [首次运行] 虚拟环境缺少 pip，正在自动修复...
    "%~dp0.venv\Scripts\python.exe" -m ensurepip --upgrade >nul 2>&1
    if errorlevel 1 (
        echo [首次运行] ensurepip 不可用，尝试使用系统 pip 修复...
        where py >nul 2>&1
        if not errorlevel 1 (
            py -3 -m pip --python "%~dp0.venv\Scripts\python.exe" install --upgrade pip >nul 2>&1
        ) else (
            python -m pip --python "%~dp0.venv\Scripts\python.exe" install --upgrade pip >nul 2>&1
        )
    )
)

"%~dp0.venv\Scripts\python.exe" -m pip --version >nul 2>&1
if errorlevel 1 (
    echo [错误] 虚拟环境缺少 pip，自动修复失败。请删除 .venv 后重新运行。
    if not defined AUTOCODE_SILENT pause
    exit /b 1
)

"%~dp0.venv\Scripts\python.exe" -c "import webview, psutil" >nul 2>&1
if errorlevel 1 (
    echo [首次运行] 正在安装依赖...
    "%~dp0.venv\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
    if errorlevel 1 (
        echo [错误] 依赖安装失败，请检查网络后重试。
        if not defined AUTOCODE_SILENT pause
        exit /b 1
    )
)

start "" /d "%~dp0" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0run_desktop.pyw"
exit /b 0
