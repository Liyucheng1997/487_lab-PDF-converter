@echo off
chcp 65001 >nul
cd /d "%~dp0"
title PDF 转 EPUB

where uv >nul 2>nul
if errorlevel 1 (
  echo 没有找到 uv。请先安装：https://docs.astral.sh/uv/
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo 第一次运行，正在创建 Python 环境并安装依赖，需要几分钟...
  uv venv --python 3.12 .venv || goto :fail
  uv pip install --python .venv\Scripts\python.exe -r requirements.txt || goto :fail
)

if not exist "tools\node_modules\mathjax-full" (
  where npm >nul 2>nul
  if not errorlevel 1 (
    echo 正在安装公式转换组件...
    pushd tools
    call npm install --no-audit --no-fund
    popd
  )
)

.venv\Scripts\python.exe run.py %*
goto :eof

:fail
echo 安装失败，请检查网络后重试。
pause
exit /b 1
