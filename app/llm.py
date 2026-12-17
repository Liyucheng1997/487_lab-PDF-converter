"""通过本机 Claude Code CLI 调用 Claude 模型。

走的是 `claude` 命令当前登录的订阅额度（claude.ai 登录），不使用 API Key：
子进程里会主动去掉 ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN，防止误走按量计费。
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import LLM_CWD, MODELS


class LLMError(Exception):
    """调用失败（可重试）。"""


class QuotaError(LLMError):
    """订阅额度用完或被限流，需要等额度恢复后再继续。"""


class Cancelled(Exception):
    pass


@dataclass
class LLMResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    stop_reason: str = ""


@dataclass
class ProcRegistry:
    """记录一个任务正在运行的子进程，取消时统一结束。"""
    procs: set = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)
    cancelled: threading.Event = field(default_factory=threading.Event)

    def add(self, p):
        with self.lock:
            self.procs.add(p)

    def discard(self, p):
        with self.lock:
            self.procs.discard(p)

    def kill_all(self):
        self.cancelled.set()
        with self.lock:
            procs = list(self.procs)
        for p in procs:
            try:
                p.kill()
            except Exception:
                pass


_claude_path: str | None = None


def find_claude() -> str:
    global _claude_path
    if _claude_path:
        return _claude_path
    cand = shutil.which("claude")
    if not cand:
        for p in (Path.home() / ".local" / "bin" / "claude.exe", Path.home() / ".local" / "bin" / "claude"):
            if p.exists():
                cand = str(p)
                break
    if not cand:
        raise LLMError("找不到 claude 命令。请先安装 Claude Code 并用订阅账号登录（终端里运行 claude，然后 /login）。")
    _claude_path = cand
    return cand


_auth_cache: tuple[float, dict] | None = None


def auth_status() -> dict:
    """返回 Claude CLI 的登录状态（不含邮箱等个人信息），结果缓存一分钟。"""
    global _auth_cache
    if _auth_cache and time.time() - _auth_cache[0] < 60:
        return _auth_cache[1]
    info = _auth_status()
    _auth_cache = (time.time(), info)
    return info


def _auth_status() -> dict:
    try:
        exe = find_claude()
        p = subprocess.run([exe, "auth", "status"], capture_output=True, timeout=30, env=_env(),
                           creationflags=_no_window())
        d = json.loads(p.stdout.decode("utf-8", "replace") or "{}")
        return {
            "ok": bool(d.get("loggedIn")),
            "authMethod": d.get("authMethod"),
            "subscription": d.get("subscriptionType"),
            "apiKeyInEnv": bool(os.environ.get("ANTHROPIC_API_KEY")),
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def image_block(path: Path) -> dict:
    media = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": media, "data": base64.b64encode(path.read_bytes()).decode("ascii")},
    }


def text_block(text: str) -> dict:
    return {"type": "text", "text": text}


_QUOTA_PAT = re.compile(r"usage limit|hit your limit|limit reached|rate.?limit|quota|out of extra usage|额度", re.I)


def call_claude(
    system: str,
    blocks: list[dict],
    *,
    model: str = "sonnet",
    effort: str = "low",
    timeout: int = 900,
    registry: ProcRegistry | None = None,
) -> LLMResult:
    """发起一次无工具、单轮的请求，返回模型输出的文本。model 是 haiku / sonnet / opus。"""
    exe = find_claude()
    cmd = [
        exe, "-p",
        "--model", MODELS.get(model, model),
        "--effort", effort,
        "--safe-mode",                 # 不加载 CLAUDE.md / 技能 / 插件 / 钩子 / MCP，登录信息照常使用
        "--tools", "",                 # 纯文本任务，不给任何工具
        "--strict-mcp-config",
        "--no-session-persistence",
        "--system-prompt", system,
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",
    ]
    msg = {"type": "user", "message": {"role": "user", "content": blocks}}
    payload = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")

    if registry and registry.cancelled.is_set():
        raise Cancelled()
    t0 = time.time()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=str(LLM_CWD), env=_env(), creationflags=_no_window())
    if registry:
        registry.add(proc)
    try:
        try:
            out, err = proc.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise LLMError(f"请求超时（{timeout} 秒）")
    finally:
        if registry:
            registry.discard(proc)
    if registry and registry.cancelled.is_set():
        raise Cancelled()

    result = None
    for line in out.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("type") == "result":
            result = d
    stderr = err.decode("utf-8", "replace").strip()
    if result is None:
        detail = stderr[-400:] or out.decode("utf-8", "replace")[-400:]
        if _QUOTA_PAT.search(detail):
            raise QuotaError(detail)
        raise LLMError(f"Claude CLI 没有返回结果（退出码 {proc.returncode}）：{detail}")

    text = result.get("result") or ""
    if result.get("is_error") or result.get("subtype") not in (None, "success"):
        status = result.get("api_error_status")
        detail = (text or stderr or str(result.get("subtype")))[:400]
        if status == 429 or _QUOTA_PAT.search(detail):
            raise QuotaError(detail)
        if status in (401, 403) or "login" in detail.lower():
            raise QuotaError(f"Claude 登录状态异常：{detail}（请在终端运行 claude 并 /login）")
        raise LLMError(f"模型返回错误：{detail}")

    usage = result.get("usage") or {}
    return LLMResult(
        text=text,
        input_tokens=int(usage.get("input_tokens", 0)) + int(usage.get("cache_creation_input_tokens", 0))
        + int(usage.get("cache_read_input_tokens", 0)),
        output_tokens=int(usage.get("output_tokens", 0)),
        seconds=time.time() - t0,
        stop_reason=str(result.get("stop_reason") or ""),
    )


def call_with_retry(system: str, blocks: list[dict], *, model: str = "sonnet", effort: str = "low",
                    registry: ProcRegistry | None = None, attempts: int = 3, on_retry=None) -> LLMResult:
    """普通错误自动重试；额度错误直接上抛，由任务暂停后等用户继续。"""
    last: Exception | None = None
    for i in range(attempts):
        try:
            return call_claude(system, blocks, model=model, effort=effort, registry=registry)
        except (QuotaError, Cancelled):
            raise
        except LLMError as e:
            last = e
            if on_retry:
                on_retry(i + 1, e)
            if registry and registry.cancelled.wait(4 * (i + 1)):
                raise Cancelled()
            elif not registry:
                time.sleep(4 * (i + 1))
    raise last or LLMError("未知错误")
