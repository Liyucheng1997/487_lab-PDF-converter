"""全局路径与默认设置。"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
JOBS_DIR = DATA / "jobs"
MINERU_HOME = DATA / "mineru"       # OCR 模型放在项目里（F 盘），不占 C 盘
LLM_CWD = DATA / "llm_cwd"          # 调用 Claude CLI 时用的空目录，避免读到任何项目配置
WEB_DIR = ROOT / "web"
TOOLS_DIR = ROOT / "tools"

# 校对模型：经本机 Claude Code 登录的订阅额度调用
MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}
MODEL_NAMES = {"haiku": "Haiku 5.5", "sonnet": "Sonnet 5.5", "opus": "Opus 5.5"}

HOST = os.environ.get("PDF2EPUB_HOST", "127.0.0.1")
PORT = int(os.environ.get("PDF2EPUB_PORT", "8487"))

DEFAULT_OPTIONS = {
    "tier": "standard",        # OCR 档位：basic / standard / advanced
    "proofread": "fast",       # 校对方式：fast（只看文本，输出修改清单）/ careful（每页都对照扫描图）/ off（不校对）
    "model": "sonnet",         # 校对模型：haiku / sonnet / opus
    "concurrency": 4,          # 同时进行的校对请求数
    "ocr_workers": "auto",     # 同时运行的 OCR 进程数：auto / 1 / 2 / 3
    "math": "mathml",          # 公式输出：mathml / svg
    "cover": True,             # 用第一页做封面
    "pages": "",               # 页码范围，如 "1-50"；空 = 全部
}


def subprocess_env() -> dict[str, str]:
    """OCR 子进程用的环境变量。"""
    env = dict(os.environ)
    env["MINERU_HOME"] = str(MINERU_HOME)
    env["MINERU_TELEMETRY_DISABLED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


for _d in (JOBS_DIR, MINERU_HOME, LLM_CWD):
    _d.mkdir(parents=True, exist_ok=True)
