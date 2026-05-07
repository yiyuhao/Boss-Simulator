"""统一的 AI 调用日志：每次调用一份独立日志文件，方便排查。"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from . import config


_console_logger: Optional[logging.Logger] = None
_console_lock = threading.Lock()


def get_console_logger() -> logging.Logger:
    """获取一个写到 stderr 的 logger，所有脚本共用。"""
    global _console_logger
    if _console_logger is not None:
        return _console_logger
    with _console_lock:
        if _console_logger is not None:
            return _console_logger
        logger = logging.getLogger("boss")
        logger.setLevel(logging.INFO)
        if not logger.handlers:
            h = logging.StreamHandler(stream=sys.stderr)
            h.setFormatter(
                logging.Formatter(
                    "[%(asctime)s] [%(levelname)s] [%(threadName)s] %(message)s",
                    datefmt="%H:%M:%S",
                )
            )
            logger.addHandler(h)
            logger.propagate = False
        _console_logger = logger
        return logger


def new_run_id() -> str:
    """简短的 run_id：时间戳 + 4位随机。"""
    return f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:4]}"


def log_ai_call(
    agent_name: str,
    purpose: str,
    prompt: str,
    stdout: str,
    stderr: str,
    return_code: int,
    cwd: Optional[Path] = None,
) -> Path:
    """落盘一次 AI 调用。返回日志文件路径。"""
    config.ensure_runtime_dirs()
    run_id = new_run_id()
    fname = f"{run_id}-{agent_name}-{purpose}.log"
    fpath = config.LOGS_DIR / fname
    pid = os.getpid()
    parts = [
        f"# agent: {agent_name}",
        f"# purpose: {purpose}",
        f"# pid: {pid}",
        f"# cwd: {cwd if cwd else ''}",
        f"# return_code: {return_code}",
        "",
        "===== PROMPT =====",
        prompt,
        "",
        "===== STDOUT =====",
        stdout or "",
        "",
        "===== STDERR =====",
        stderr or "",
        "",
    ]
    fpath.write_text("\n".join(parts), encoding="utf-8")
    return fpath


def begin_ai_call_log(
    agent_name: str,
    purpose: str,
    prompt: str,
    cwd: Optional[Path],
    child_pid: int,
) -> Path:
    """创建一次 AI 调用的 live log，子进程运行中会持续追加。"""
    config.ensure_runtime_dirs()
    run_id = new_run_id()
    fname = f"{run_id}-{agent_name}-{purpose}.log"
    fpath = config.LOGS_DIR / fname
    parts = [
        f"# agent: {agent_name}",
        f"# purpose: {purpose}",
        f"# pid: {os.getpid()}",
        f"# child_pid: {child_pid}",
        f"# cwd: {cwd if cwd else ''}",
        "# return_code: running",
        "",
        "===== PROMPT =====",
        prompt,
        "",
        "===== LIVE OUTPUT =====",
        "",
    ]
    fpath.write_text("\n".join(parts), encoding="utf-8")
    return fpath
