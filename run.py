"""启动 PDF 转 EPUB 服务：python run.py（或双击 start.bat）。

  --no-browser       不自动打开网页（由 AI Reader 等程序在后台启动时用）
  --parent-pid PID   这个进程退出时，服务也跟着退出
"""
from __future__ import annotations

import argparse
import os
import threading
import urllib.request
import webbrowser

import uvicorn

from app.config import HOST, PORT


def already_running(url: str) -> bool:
    try:
        with urllib.request.urlopen(url + "/api/status", timeout=1.5) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def exit_with_parent(pid: int) -> None:
    """启动它的程序（AI Reader）退出后，停掉所有转换子进程再退出；任务下次可以从断点继续。"""
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return
        ctypes.windll.kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
    else:
        import time

        while os.getppid() == pid:
            time.sleep(2)
    try:
        from app.main import manager

        manager.shutdown()
    finally:
        os._exit(0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--parent-pid", type=int, default=0)
    args = ap.parse_args()

    url = f"http://{HOST}:{PORT}"
    if already_running(url):
        # 服务已经在跑（比如 AI Reader 在后台启动的那个）：两个服务同时处理同一批任务会打架，直接用现成的
        print(f"\n  PDF 转 EPUB 已经在运行：{url}\n")
        if not args.no_browser:
            webbrowser.open(url)
        return
    if args.parent_pid:
        threading.Thread(target=exit_with_parent, args=(args.parent_pid,), daemon=True).start()
    if not args.no_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    print(f"\n  PDF 转 EPUB 已启动：{url}\n  关闭这个窗口即可停止服务。\n", flush=True)
    uvicorn.run("app.main:app", host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
