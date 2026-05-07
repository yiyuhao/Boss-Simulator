"""统一的 AI agent 抽象：ClaudeAgent / CodexAgent。

接口：
    BaseAgent.run_structured(prompt, purpose, cwd) -> dict
        要求 LLM 返回 JSON，调用方负责解析后续语义。
    BaseAgent.run_dev(prompt, purpose, cwd) -> bool
        让 agent 在 cwd（一个独立 worktree）里"先 plan 再实现"，并自行 git commit。

两种调用都通过 subprocess 执行，并把运行中输出与最终完整输入输出写入 .boss/logs。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional

from . import config
from .logging_utils import begin_ai_call_log, get_console_logger


# ---------- JSON 提取 ----------

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.DOTALL)


def _extract_json(text: str) -> Optional[dict]:
    """尽力从 LLM 输出中提取一段 JSON。

    优先级：
    1. 整段 strip 后直接 json.loads
    2. 匹配 ```json ... ``` 围栏
    3. 找第一个 { 开始 / 配对扫描出最后一个 }
    """
    if not text:
        return None
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:
        pass

    m = _JSON_FENCE_RE.search(text)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            pass

    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                snippet = text[start : i + 1]
                try:
                    return json.loads(snippet)
                except Exception:
                    return None
    return None


# ---------- BaseAgent ----------

class AgentError(RuntimeError):
    pass


def _ellipsize(text: str, max_len: int = 160) -> str:
    text = " ".join((text or "").split())
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def _agent_heartbeat_interval() -> float:
    raw = os.environ.get("BOSS_AGENT_HEARTBEAT_SEC", "15")
    try:
        value = float(raw)
    except ValueError:
        return 15.0
    return max(0.0, value)


def _agent_idle_timeout() -> float:
    """子进程多久没新输出就视为卡死并杀进程树；0 表示关闭。"""
    raw = os.environ.get("BOSS_AGENT_IDLE_TIMEOUT_SEC", "600")
    try:
        value = float(raw)
    except ValueError:
        return 600.0
    return max(0.0, value)


def _terminate_process_tree(proc: "subprocess.Popen[str]") -> None:
    """杀掉子进程及其所有后代。Windows 下 proc.kill() 只会杀直接子进程，
    遗留 codex/PowerShell/Unity 等孙进程，所以这里用 taskkill /T /F 兜底。"""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


_WINDOWS_DIRECT_EXEC_EXTS = (".exe", ".cmd", ".bat", ".com")
_WINDOWS_UNSUPPORTED_SCRIPT_EXTS = (".ps1",)


def _is_directly_launchable(path: str, is_windows: bool) -> bool:
    if not is_windows:
        return True
    return Path(path).suffix.lower() in _WINDOWS_DIRECT_EXEC_EXTS


def _existing_file(path: str) -> Optional[str]:
    try:
        p = Path(os.path.expandvars(path)).expanduser()
        if p.is_file():
            return str(p)
    except OSError:
        return None
    return None


def _resolve_agent_binary(
    binary: str,
    env_var: str,
    display_name: str,
    *,
    env: Optional[Mapping[str, str]] = None,
    which: Callable[[str], Optional[str]] = shutil.which,
    is_windows: Optional[bool] = None,
) -> str:
    """Resolve a CLI binary to something subprocess can launch directly.

    On Windows, npm global commands often include an extensionless shell script,
    a .ps1 script, and a .cmd shim. CreateProcess cannot directly launch the
    shell/PowerShell scripts when subprocess is called with shell=False, so we
    prefer direct executable shims.
    """
    env = os.environ if env is None else env
    is_windows = os.name == "nt" if is_windows is None else is_windows

    override = env.get(env_var)
    if override:
        resolved = _existing_file(override)
        if resolved is None:
            raise AgentError(
                f"{env_var} 指向的 {display_name} 不存在: {override}"
            )
        if not _is_directly_launchable(resolved, is_windows):
            raise AgentError(
                f"{env_var} 指向的文件无法直接启动: {resolved}。"
                f"请改为指向 .cmd/.exe/.bat/.com 文件。"
            )
        return resolved

    searched: List[str] = []
    rejected: List[str] = []

    def try_which(name: str) -> Optional[str]:
        searched.append(name)
        found = which(name)
        if not found:
            return None
        if _is_directly_launchable(found, is_windows):
            return found
        rejected.append(found)
        return None

    def try_file(path: Path) -> Optional[str]:
        searched.append(str(path))
        found = _existing_file(str(path))
        if not found:
            return None
        if _is_directly_launchable(found, is_windows):
            return found
        rejected.append(found)
        return None

    if is_windows:
        base_path = Path(binary)
        names: List[str]
        if base_path.suffix:
            names = [binary]
        else:
            names = [f"{binary}{ext}" for ext in _WINDOWS_DIRECT_EXEC_EXTS]
            names.append(binary)

        for name in names:
            resolved = try_which(name)
            if resolved:
                return resolved

        appdata = env.get("APPDATA")
        if appdata and not base_path.parent.parts:
            npm_dir = Path(appdata) / "npm"
            for ext in _WINDOWS_DIRECT_EXEC_EXTS:
                resolved = try_file(npm_dir / f"{binary}{ext}")
                if resolved:
                    return resolved

        if not base_path.suffix:
            for ext in _WINDOWS_UNSUPPORTED_SCRIPT_EXTS:
                try_which(f"{binary}{ext}")
                if appdata:
                    try_file(Path(appdata) / "npm" / f"{binary}{ext}")
    else:
        resolved = try_which(binary)
        if resolved:
            return resolved

    detail = ""
    if rejected:
        detail = (
            f" 找到了但无法直接启动的文件: {', '.join(rejected)}。"
            "Windows 下请使用 .cmd/.exe/.bat/.com。"
        )
    raise AgentError(
        f"未找到可执行文件 '{binary}'（{display_name}）。"
        f"{detail} 可通过环境变量 {env_var} 指定完整路径。"
        f"已检查: {', '.join(searched)}"
    )


class BaseAgent(ABC):
    name: str = "base"

    @abstractmethod
    def _structured_cmd(self, prompt: str, cwd: Path, purpose: str) -> List[str]:
        ...

    @abstractmethod
    def _dev_cmd(self, prompt: str, cwd: Path) -> List[str]:
        ...

    def _stdin_for_run(self, prompt: str) -> Optional[str]:
        return None

    def _env_for_run(self, cwd: Path, env: Dict[str, str]) -> Dict[str, str]:
        return config.git_safe_env(env, extra=[cwd])

    def _run(
        self,
        cmd: List[str],
        prompt: str,
        purpose: str,
        cwd: Path,
        timeout: Optional[int] = None,
    ) -> subprocess.CompletedProcess:
        logger = get_console_logger()
        logger.info(
            "[%s] launch (%s) cwd=%s cmd=%s",
            self.name,
            purpose,
            cwd,
            " ".join(shlex.quote(c) for c in cmd),
        )
        env = self._env_for_run(cwd, os.environ.copy())
        stdin_data = self._stdin_for_run(prompt)
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.PIPE if stdin_data is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except FileNotFoundError as e:
            raise AgentError(
                f"未找到可执行文件 '{cmd[0]}'，请确认已安装并在 PATH 中。原始错误: {e}"
            ) from e

        log_path = begin_ai_call_log(
            self.name,
            purpose,
            prompt,
            cwd,
            child_pid=proc.pid,
        )
        logger.info(
            "[%s] running (%s) pid=%s live_log=%s",
            self.name,
            purpose,
            proc.pid,
            log_path,
        )

        stdout_parts: List[str] = []
        stderr_parts: List[str] = []
        counts = {"stdout": 0, "stderr": 0}
        output_lock = threading.Lock()
        log_lock = threading.Lock()
        started_at = time.monotonic()
        last_output_at = started_at

        def append_log(text: str) -> None:
            with log_lock:
                with log_path.open("a", encoding="utf-8") as f:
                    f.write(text)

        def remember(stream_name: str, line: str, sink: List[str]) -> None:
            nonlocal last_output_at
            with output_lock:
                sink.append(line)
                counts[stream_name] += len(line.encode("utf-8", errors="replace"))
                last_output_at = time.monotonic()
            suffix = "" if line.endswith("\n") else "\n"
            append_log(f"[{stream_name}] {line}{suffix}")
            self._log_live_output_line(stream_name, line, purpose, logger)

        def reader(stream_name: str, sink: List[str]) -> None:
            pipe = proc.stdout if stream_name == "stdout" else proc.stderr
            if pipe is None:
                return
            try:
                for line in iter(pipe.readline, ""):
                    if line == "":
                        break
                    remember(stream_name, line, sink)
            finally:
                pipe.close()

        stdout_thread = threading.Thread(
            target=reader,
            args=("stdout", stdout_parts),
            name=f"{purpose}-stdout",
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=reader,
            args=("stderr", stderr_parts),
            name=f"{purpose}-stderr",
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()

        if stdin_data is not None and proc.stdin is not None:
            try:
                proc.stdin.write(stdin_data)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        heartbeat_interval = _agent_heartbeat_interval()
        idle_timeout = _agent_idle_timeout()
        next_heartbeat = started_at + heartbeat_interval
        timed_out = False
        idle_timed_out = False
        while proc.poll() is None:
            now = time.monotonic()
            elapsed = now - started_at
            if timeout is not None and elapsed >= timeout:
                timed_out = True
                _terminate_process_tree(proc)
                break
            with output_lock:
                idle = now - last_output_at
            if idle_timeout > 0 and idle >= idle_timeout:
                idle_timed_out = True
                _terminate_process_tree(proc)
                break
            if heartbeat_interval > 0 and now >= next_heartbeat:
                with output_lock:
                    stdout_bytes = counts["stdout"]
                    stderr_bytes = counts["stderr"]
                logger.info(
                    "[%s] still running (%s) pid=%s elapsed=%.0fs idle=%.0fs "
                    "stdout=%dB stderr=%dB log=%s",
                    self.name,
                    purpose,
                    proc.pid,
                    elapsed,
                    idle,
                    stdout_bytes,
                    stderr_bytes,
                    log_path,
                )
                next_heartbeat = now + heartbeat_interval
            time.sleep(0.2)

        try:
            return_code = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _terminate_process_tree(proc)
            return_code = proc.wait()

        stdout_thread.join(timeout=5)
        stderr_thread.join(timeout=5)
        stdout = "".join(stdout_parts)
        stderr = "".join(stderr_parts)

        if timed_out:
            stderr = (stderr or "") + "\n[TIMEOUT]"
            append_log(
                "\n===== STDOUT =====\n"
                f"{stdout or ''}\n"
                "===== STDERR =====\n"
                f"{stderr or ''}\n"
                "===== RESULT =====\n"
                "return_code: -1\n"
            )
            logger.error(
                "[%s] timeout (%s) pid=%s log=%s",
                self.name,
                purpose,
                proc.pid,
                log_path,
            )
            raise AgentError(f"{self.name} {purpose} 调用超时，log={log_path}")

        if idle_timed_out:
            stderr = (stderr or "") + f"\n[IDLE_TIMEOUT idle>={idle_timeout:.0f}s]"
            append_log(
                "\n===== STDOUT =====\n"
                f"{stdout or ''}\n"
                "===== STDERR =====\n"
                f"{stderr or ''}\n"
                "===== RESULT =====\n"
                "return_code: -1\n"
            )
            logger.error(
                "[%s] idle timeout (%s) pid=%s idle>=%.0fs log=%s",
                self.name,
                purpose,
                proc.pid,
                idle_timeout,
                log_path,
            )
            raise AgentError(
                f"{self.name} {purpose} idle 超时（无输出>= {idle_timeout:.0f}s），log={log_path}"
            )

        append_log(
            "\n===== STDOUT =====\n"
            f"{stdout or ''}\n"
            "===== STDERR =====\n"
            f"{stderr or ''}\n"
            "===== RESULT =====\n"
            f"return_code: {return_code}\n"
        )
        logger.info(
            "[%s] done (%s) rc=%s log=%s",
            self.name,
            purpose,
            return_code,
            log_path,
        )
        return subprocess.CompletedProcess(cmd, return_code, stdout, stderr)

    def run_structured(
        self, prompt: str, purpose: str, cwd: Optional[Path] = None
    ) -> dict:
        cwd = cwd or config.CONTROL_ROOT
        cmd = self._structured_cmd(prompt, cwd, purpose)
        proc = self._run(cmd, prompt, purpose, cwd)
        if proc.returncode != 0:
            raise AgentError(
                f"{self.name} {purpose} 退出码 {proc.returncode}，详见日志"
            )
        text = self._extract_text_for_structured(proc.stdout)
        data = _extract_json(text)
        if data is None:
            raise AgentError(
                f"{self.name} {purpose} 未返回有效 JSON（详见日志）"
            )
        return data

    def run_dev(
        self, prompt: str, purpose: str, cwd: Path, timeout: Optional[int] = None
    ) -> bool:
        cmd = self._dev_cmd(prompt, cwd)
        proc = self._run(cmd, prompt, purpose, cwd, timeout=timeout)
        return proc.returncode == 0

    def _extract_text_for_structured(self, stdout: str) -> str:
        """子类可覆盖：从 stdout 中提取 LLM 的"最终文本"，再做 JSON 解析。"""
        return stdout

    def _log_live_output_line(
        self,
        stream_name: str,
        line: str,
        purpose: str,
        logger,
    ) -> None:
        """子类可覆盖：把机器输出压缩成人类可读进度。"""
        return None


# ---------- Claude ----------

class ClaudeAgent(BaseAgent):
    name = "claude"

    def __init__(self, binary: str = "claude") -> None:
        self.binary = binary

    def _structured_cmd(self, prompt: str, cwd: Path, purpose: str) -> List[str]:
        # 用 --output-format json 获取结构化结果，再从其中取 result 字段。
        return [
            self.binary,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--permission-mode",
            "bypassPermissions",
        ]

    def _dev_cmd(self, prompt: str, cwd: Path) -> List[str]:
        return [
            self.binary,
            "-p",
            prompt,
            "--permission-mode",
            "bypassPermissions",
            "--dangerously-skip-permissions",
            "--add-dir",
            str(cwd),
        ]

    def _extract_text_for_structured(self, stdout: str) -> str:
        # claude --output-format json 输出形如 {"type":"result","subtype":"success","result":"..."}。
        try:
            obj = json.loads(stdout.strip())
            if isinstance(obj, dict) and "result" in obj:
                return str(obj["result"])
        except Exception:
            pass
        return stdout


# ---------- Codex ----------

def _path_is_inside(path: Path, root: Path) -> bool:
    try:
        path.absolute().relative_to(root.absolute())
        return True
    except ValueError:
        return False


def _resolve_gitdir(cwd: Path) -> Optional[Path]:
    marker = cwd / ".git"
    if marker.is_dir():
        return marker
    if not marker.is_file():
        return None
    try:
        text = marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    prefix = "gitdir:"
    if not text.casefold().startswith(prefix):
        return None
    raw = text[len(prefix):].strip()
    gitdir = Path(raw)
    if not gitdir.is_absolute():
        gitdir = cwd / gitdir
    return gitdir


def _resolve_common_gitdir(gitdir: Path) -> Optional[Path]:
    commondir_file = gitdir / "commondir"
    if not commondir_file.is_file():
        if gitdir.parent.name == "worktrees":
            return gitdir.parent.parent
        return None
    try:
        raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not raw:
        return None
    common = Path(raw)
    if not common.is_absolute():
        common = gitdir / common
    return common


def _git_metadata_write_dirs(cwd: Path) -> List[Path]:
    """External git metadata dirs Codex must write when cwd is a worktree."""
    gitdir = _resolve_gitdir(cwd)
    if gitdir is None:
        return []
    candidates = [gitdir]
    common_gitdir = _resolve_common_gitdir(gitdir)
    if common_gitdir is not None:
        candidates.append(common_gitdir)

    out: List[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            normalized = candidate.resolve()
        except OSError:
            normalized = candidate.absolute()
        if not normalized.exists() or _path_is_inside(normalized, cwd):
            continue
        key = os.path.normcase(str(normalized))
        if key in seen:
            continue
        seen.add(key)
        out.append(normalized)
    return out


class CodexAgent(BaseAgent):
    name = "codex"

    def __init__(self, binary: str = "codex") -> None:
        self.binary = binary

    def _structured_cmd(self, prompt: str, cwd: Path, purpose: str) -> List[str]:
        cmd = [
            self.binary,
            "exec",
            "--ephemeral",
            "--json",
            "-c",
            "shell_environment_policy.inherit=all",
            "--sandbox",
            "read-only",
            "-C",
            str(cwd),
            "--skip-git-repo-check",
        ]
        schema = self._schema_for_structured_purpose(purpose)
        if schema is not None:
            cmd.extend(["--output-schema", str(schema)])
        cmd.append("-")
        return cmd

    def _dev_cmd(self, prompt: str, cwd: Path) -> List[str]:
        cmd = [
            self.binary,
            "exec",
            "--full-auto",
            "-c",
            "shell_environment_policy.inherit=all",
            "-C",
            str(cwd),
        ]
        extra_dirs = _git_metadata_write_dirs(cwd)
        handoff_dir = config.HANDOFF_DIR
        if handoff_dir.exists() and not _path_is_inside(handoff_dir, cwd):
            extra_dirs.append(handoff_dir)

        seen: set[str] = set()
        for extra_dir in extra_dirs:
            try:
                normalized = extra_dir.resolve()
            except OSError:
                normalized = extra_dir.absolute()
            key = os.path.normcase(str(normalized))
            if key in seen:
                continue
            seen.add(key)
            cmd.extend(["--add-dir", str(extra_dir)])
        cmd.append("-")
        return cmd

    def _stdin_for_run(self, prompt: str) -> Optional[str]:
        return prompt

    def _extract_text_for_structured(self, stdout: str) -> str:
        final_message: Optional[str] = None
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            item = event.get("item")
            if not isinstance(item, dict):
                continue
            if item.get("type") == "agent_message" and isinstance(
                item.get("text"), str
            ):
                final_message = item["text"]
        return final_message if final_message is not None else stdout

    def _log_live_output_line(
        self,
        stream_name: str,
        line: str,
        purpose: str,
        logger,
    ) -> None:
        if stream_name != "stdout":
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return

        event_type = event.get("type")
        if event_type == "thread.started":
            thread_id = event.get("thread_id") or ""
            logger.info("[codex] %s thread started %s", purpose, thread_id)
            return
        if event_type == "turn.started":
            logger.info("[codex] %s turn started", purpose)
            return
        if event_type == "turn.completed":
            usage = event.get("usage")
            if isinstance(usage, dict):
                in_tokens = usage.get("input_tokens")
                out_tokens = usage.get("output_tokens")
                logger.info(
                    "[codex] %s turn completed tokens in=%s out=%s",
                    purpose,
                    in_tokens,
                    out_tokens,
                )
            else:
                logger.info("[codex] %s turn completed", purpose)
            return

        item = event.get("item")
        if not isinstance(item, dict):
            return
        item_type = item.get("type") or "item"
        if event_type == "item.started":
            if item_type == "command_execution":
                logger.info(
                    "[codex] %s command started: %s",
                    purpose,
                    _ellipsize(str(item.get("command") or "")),
                )
            else:
                logger.info("[codex] %s %s started", purpose, item_type)
            return
        if event_type == "item.completed":
            if item_type == "command_execution":
                logger.info(
                    "[codex] %s command completed rc=%s",
                    purpose,
                    item.get("exit_code"),
                )
            elif item_type == "agent_message":
                text = item.get("text") if isinstance(item.get("text"), str) else ""
                logger.info(
                    "[codex] %s agent message received chars=%d",
                    purpose,
                    len(text),
                )
            else:
                logger.info("[codex] %s %s completed", purpose, item_type)

    def _schema_for_structured_purpose(self, purpose: str) -> Optional[Path]:
        schema_dir = Path(__file__).resolve().parent / "schemas"
        if purpose == "split-story":
            return schema_dir / "split_story.schema.json"
        if purpose.startswith("split-task-story-"):
            return schema_dir / "split_task.schema.json"
        return None


# ---------- Factory ----------

def build_agent(kind: str) -> BaseAgent:
    kind = (kind or "").lower()
    if kind == config.AgentKind.CLAUDE.value:
        binary = _resolve_agent_binary(
            "claude",
            "BOSS_CLAUDE_BIN",
            "Claude Code CLI",
        )
        return ClaudeAgent(binary)
    if kind == config.AgentKind.CODEX.value:
        binary = _resolve_agent_binary(
            "codex",
            "BOSS_CODEX_BIN",
            "Codex CLI",
        )
        return CodexAgent(binary)
    raise AgentError(f"未知 agent: {kind!r}（仅支持 claude/codex）")
