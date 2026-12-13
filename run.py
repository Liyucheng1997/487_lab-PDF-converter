"""启动 PDF 转 EPUB 网站：python run.py（或双击 start.bat）。"""
from __future__ import annotations

import sys
import threading
import webbrowser

import uvicorn

from app.config import HOST, PORT


def main():
    url = f"http://{HOST}:{PORT}"
    if "--no-browser" not in sys.argv:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    print(f"\n  PDF 转 EPUB 已启动：{url}\n  关闭这个窗口即可停止服务。\n")
    uvicorn.run("app.main:app", host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
