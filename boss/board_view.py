"""Browser view and local controls for the SQLite story/task board."""

from __future__ import annotations

import json
import math
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
from collections import defaultdict
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

from . import config
from .logging_utils import new_run_id


DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 200
MAX_JSON_BODY_BYTES = 64 * 1024

STORY_STATUSES = ("pending", "running", "done", "deleted")
TASK_STATUSES = ("pending", "running", "done", "failed")
AGENT_CHOICES = tuple(item.value for item in config.AgentKind)

RUNNING_STATUSES = {"starting", "running", "stopping"}
TERMINAL_STATUSES = {"succeeded", "failed", "stopped"}
LIVE_LOG_PATH_RE = re.compile(r"\blive_log=(?P<path>.+?\.log)(?=\s|$)")
DEV_TASK_PURPOSE_RE = re.compile(r"^dev-task-(?P<task_id>\d+)$")
CONFLICT_TASK_PURPOSE_RE = re.compile(r"^resolve-conflict-task-(?P<task_id>\d+)$")
PROCESS_PID_RE = re.compile(r"\bpid=(?P<pid>\d+)\b")
LOG_HEADER_PID_RE = re.compile(r"^# (?P<key>pid|child_pid): (?P<pid>\d+)\s*$")


class ActionValidationError(ValueError):
    """Raised when a requested web action or parameter is invalid."""


class ActionConflictError(RuntimeError):
    """Raised when another web action is already running."""

    def __init__(self, active_run: Dict[str, Any]):
        super().__init__("another run is already active")
        self.active_run = active_run


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _display_command(cmd: List[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(cmd)
    return " ".join(cmd)


def _termination_output(text: str) -> str:
    return " ".join((text or "").split())[:500]


def _terminate_pid_tree(pid: int) -> str:
    if pid <= 0:
        return f"pid={pid} skipped invalid_pid"
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True,
                check=False,
                timeout=10,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            output = _termination_output(result.stdout or result.stderr)
            return f"pid={pid} taskkill_rc={result.returncode} {output}".rstrip()
        except (OSError, subprocess.SubprocessError) as exc:
            return f"pid={pid} taskkill_error={exc}"
    try:
        os.killpg(pid, signal.SIGKILL)
        return f"pid={pid} killpg=sent"
    except OSError as exc:
        try:
            os.kill(pid, signal.SIGKILL)
            return f"pid={pid} killpg_error={exc}; kill=sent"
        except OSError as kill_exc:
            return f"pid={pid} killpg_error={exc}; kill_error={kill_exc}"


def _terminate_process_tree(proc: "subprocess.Popen[str]") -> str:
    if proc.poll() is not None:
        return f"pid={proc.pid} skipped already_exited"
    result = _terminate_pid_tree(int(proc.pid))
    try:
        proc.kill()
    except OSError as exc:
        result = f"{result}; proc_kill_error={exc}"
    return result


def _default_action_definitions() -> Dict[str, Dict[str, Any]]:
    return {
        "generate-stories-and-tasks": {
            "id": "generate-stories-and-tasks",
            "title": "步骤1：拆 Story / Task",
            "script": "1_generate_stories_and_tasks.py",
            "requires_target_root": True,
            "target_root_flag": "--target-root",
            "description": "读取 docs/** 必要知识库，把本轮需求增量拆成 story 与 task。",
            "button_label": "执行拆分",
            "params": [
                {
                    "name": "engineer_num",
                    "flag": "--engineer-num",
                    "label": "工程师数量",
                    "type": "int",
                    "default": 1,
                    "min": 1,
                    "note": "拆 task 时用于评估并发工程师数量；必须 >= 1。",
                },
                {
                    "name": "agent",
                    "flag": "--agent",
                    "label": "AI Agent",
                    "type": "choice",
                    "default": config.AgentKind.CODEX.value,
                    "choices": list(AGENT_CHOICES),
                    "note": "选择用于拆分 story/task 的 CLI；使用 claude 前需已登录 Claude Code。",
                },
                {
                    "name": "reset_board",
                    "flag": "--reset-board",
                    "label": "重置看板",
                    "type": "bool",
                    "default": False,
                    "note": "勾选后会先清空 .boss/board.sqlite 中的 story/task 数据再重新拆分。",
                },
            ],
        },
        "go-to-work": {
            "id": "go-to-work",
            "title": "步骤2：并行开发",
            "script": "2_go_to_work.py",
            "requires_target_root": True,
            "target_root_flag": "--target-root",
            "description": "按看板中的待处理 task 创建 worktree，驱动 AI agent 开发并合回当前分支。",
            "button_label": "开始开发",
            "params": [
                {
                    "name": "max_task_num",
                    "flag": "--max-task-num",
                    "label": "最多任务数",
                    "type": "int",
                    "default": 100,
                    "min": 1,
                    "note": "本次最多完成的 task 数量；达到后脚本退出，必须 >= 1。",
                },
                {
                    "name": "engineer_num",
                    "flag": "--engineer-num",
                    "label": "并发工程师",
                    "type": "int",
                    "default": 1,
                    "min": 1,
                    "note": "同时运行的工程师 agent 数量；会影响 worktree 和 AI 调用并发，必须 >= 1。",
                },
                {
                    "name": "agent",
                    "flag": "--agent",
                    "label": "AI Agent",
                    "type": "choice",
                    "default": config.AgentKind.CODEX.value,
                    "choices": list(AGENT_CHOICES),
                    "note": "选择实际开发使用的 CLI；使用 claude 前需已登录 Claude Code。",
                },
                {
                    "name": "target_root",
                    "flag": "--target-root",
                    "label": "目标仓库",
                    "type": "path",
                    "default": "",
                    "default_from_target_root": True,
                    "note": "被开发的目标项目仓库根目录；留空时使用当前自动识别的目标仓库。",
                },
                {
                    "name": "retry_failed",
                    "flag": "--retry-failed",
                    "label": "重试失败任务",
                    "type": "bool",
                    "default": False,
                    "note": "勾选后会先把 failed task 重置为 pending，再继续分配。",
                },
            ],
        },
    }


class WebActionManager:
    """Start and track the fixed local scripts exposed by the board page."""

    def __init__(
        self,
        *,
        project_root: Path = config.CONTROL_ROOT,
        log_dir: Path = config.RUNS_DIR / "web-actions",
        db_path: Optional[Path] = None,
        agent_log_dir: Optional[Path] = None,
        actions: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        self.project_root = Path(project_root)
        self.log_dir = Path(log_dir)
        self.db_path = Path(db_path) if db_path is not None else config.DB_PATH
        self.agent_log_dir = Path(agent_log_dir) if agent_log_dir is not None else config.LOGS_DIR
        self.actions = actions or _default_action_definitions()
        self._lock = threading.Lock()
        self._runs: Dict[str, Dict[str, Any]] = {}
        self._active_run_id: Optional[str] = None
        self._import_existing_runs()

    def actions_payload(self) -> Dict[str, Any]:
        with self._lock:
            active_run = self._active_run_locked()
            return {
                "ok": True,
                "actions": [self._public_action(action) for action in self.actions.values()],
                "active_run_id": active_run["id"] if active_run else None,
                "active_run": self._serialize_run_locked(active_run) if active_run else None,
            }

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return None
            return self._serialize_run_locked(run)

    def stop_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        proc: Optional[subprocess.Popen[str]] = None
        should_log = False
        log_path: Optional[Path] = None
        now = _utc_now()

        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return None
            if run.get("status") in TERMINAL_STATUSES:
                return self._serialize_run_locked(run)
            if not run.get("stop_requested"):
                should_log = True
            run["stop_requested"] = True
            run["stop_requested_time"] = now
            run["status"] = "stopping"
            run["error"] = "用户强制停止"
            proc = run.get("proc")
            log_path = Path(str(run["log_path"]))
            run_pid = self._int_pid(run.get("pid"))

        if should_log:
            self._append_log(run_id, f"\n[board-view] 用户请求强制停止：{now}\n")
        candidate_pids = self._stop_candidate_pids(log_path, proc, run_pid)
        with self._lock:
            run = self._runs.get(run_id)
            if run is not None:
                run["stop_candidate_pids"] = candidate_pids
        termination_logs = self._terminate_stop_candidates(proc, candidate_pids)
        if termination_logs:
            self._append_log(
                run_id,
                "[board-view] 强制停止进程树：\n"
                + "".join(f"[board-view]   {line}\n" for line in termination_logs),
            )

        should_finish_now = proc is None
        if proc is not None:
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                should_finish_now = False
            else:
                should_finish_now = True

        if should_finish_now:
            finish_fields = []
            if proc is None:
                finish_fields.append("no_process_handle: true")
            else:
                finish_fields.append("process_handle_exited: true")
            self._finish_stopped_run(run_id, now, finish_fields)

        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return None
            return self._serialize_run_locked(run)

    def start_run(self, action_id: str, params: Dict[str, Any]) -> Dict[str, Any]:
        action = self.actions.get(action_id)
        if action is None:
            raise ActionValidationError(f"未知执行入口：{action_id}")

        script_path = self.project_root / str(action["script"])
        if not script_path.is_file():
            raise ActionValidationError(f"脚本不存在：{script_path}")

        args, normalized_params = self._build_args(action, params)
        target_root = self._target_root_for_action(action, normalized_params)
        env = os.environ.copy()
        if target_root is not None:
            target_root_text = str(target_root)
            if "target_root" not in normalized_params:
                args.extend([str(action.get("target_root_flag", "--target-root")), target_root_text])
                normalized_params["target_root"] = target_root_text
            env["BOSS_TARGET_ROOT"] = target_root_text

        run_id = new_run_id()
        log_path = self.log_dir / f"{run_id}-{action_id}.log"
        command = [sys.executable, str(script_path), *args]
        command_display = _display_command(command)
        now = _utc_now()
        run = {
            "id": run_id,
            "action_id": action_id,
            "action_title": action["title"],
            "script": action["script"],
            "params": normalized_params,
            "command": command,
            "command_display": command_display,
            "cwd": str(self.project_root),
            "log_path": str(log_path),
            "status": "starting",
            "pid": None,
            "proc": None,
            "stop_requested": False,
            "stop_requested_time": None,
            "return_code": None,
            "error": None,
            "started_time": now,
            "ended_time": None,
        }

        with self._lock:
            active_run = self._active_run_locked()
            if active_run is not None:
                raise ActionConflictError(self._serialize_run_locked(active_run))
            self._runs[run_id] = run
            self._active_run_id = run_id

        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._write_initial_log(log_path, run)

        try:
            proc = subprocess.Popen(
                command,
                cwd=str(self.project_root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=os.name != "nt",
            )
        except OSError as exc:
            self._finish_failed_start(run_id, str(exc))
            return self.get_run(run_id) or run

        with self._lock:
            run["pid"] = proc.pid
            run["proc"] = proc
            run["status"] = "running"

        thread = threading.Thread(
            target=self._collect_process,
            args=(run_id, proc),
            name=f"web-action-{run_id}",
            daemon=True,
        )
        thread.start()
        return self.get_run(run_id) or run

    def _build_args(self, action: Dict[str, Any], params: Dict[str, Any]) -> tuple[List[str], Dict[str, Any]]:
        if not isinstance(params, dict):
            raise ActionValidationError("params 必须是对象。")

        args: List[str] = []
        normalized: Dict[str, Any] = {}
        for param in action.get("params", []):
            name = str(param["name"])
            raw = params.get(name, param.get("default"))
            param_type = param.get("type")

            if param_type == "int":
                try:
                    value = int(raw)
                except (TypeError, ValueError):
                    raise ActionValidationError(f"{param['label']} 必须是整数。") from None
                minimum = int(param.get("min", 1))
                if value < minimum:
                    raise ActionValidationError(f"{param['label']} 必须 >= {minimum}。")
                normalized[name] = value
                args.extend([str(param["flag"]), str(value)])
            elif param_type == "choice":
                value = str(raw)
                choices = [str(choice) for choice in param.get("choices", [])]
                if value not in choices:
                    raise ActionValidationError(f"{param['label']} 只能是：{', '.join(choices)}。")
                normalized[name] = value
                args.extend([str(param["flag"]), value])
            elif param_type == "bool":
                value = self._parse_bool(raw)
                normalized[name] = value
                if value:
                    args.append(str(param["flag"]))
            elif param_type in ("path", "text"):
                value = str(raw or "").strip()
                if param_type == "path" and not value and param.get("default_from_target_root"):
                    try:
                        value = str(config.require_target_root())
                    except RuntimeError as exc:
                        raise ActionValidationError(str(exc)) from None
                if not value and param.get("required"):
                    raise ActionValidationError(f"{param['label']} 不能为空。")
                if value:
                    normalized[name] = value
                    args.extend([str(param["flag"]), value])
            else:
                raise ActionValidationError(f"不支持的参数类型：{param_type}")
        return args, normalized

    @staticmethod
    def _target_root_for_action(
        action: Dict[str, Any],
        normalized_params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Path]:
        if not action.get("requires_target_root"):
            return None
        if normalized_params and normalized_params.get("target_root"):
            return Path(str(normalized_params["target_root"])).expanduser()
        try:
            return config.require_target_root()
        except RuntimeError as exc:
            raise ActionValidationError(str(exc)) from None

    @staticmethod
    def _parse_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().casefold()
            if lowered in {"1", "true", "yes", "on"}:
                return True
            if lowered in {"0", "false", "no", "off", ""}:
                return False
        if value in (0, None):
            return False
        if value == 1:
            return True
        raise ActionValidationError("布尔参数必须是 true 或 false。")

    def _public_param(self, param: Dict[str, Any]) -> Dict[str, Any]:
        public = dict(param)
        if public.get("default_from_target_root"):
            try:
                public["default"] = str(config.require_target_root())
            except RuntimeError:
                public["default"] = public.get("default", "")
        return public

    def _public_action(self, action: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": action["id"],
            "title": action["title"],
            "script": action["script"],
            "description": action["description"],
            "button_label": action["button_label"],
            "params": [self._public_param(param) for param in action["params"]],
        }

    def _active_run_locked(self) -> Optional[Dict[str, Any]]:
        if self._active_run_id is None:
            return None
        active_run = self._runs.get(self._active_run_id)
        if active_run is None or active_run.get("status") not in RUNNING_STATUSES:
            self._active_run_id = None
            return None
        return active_run

    def _serialize_run_locked(self, run: Dict[str, Any]) -> Dict[str, Any]:
        log_path = Path(str(run["log_path"]))
        log = self._read_log_text(log_path)
        log_tabs = [
            {
                "id": "main",
                "title": "主循环输出",
                "kind": "script",
                "path": str(log_path),
                "log": log,
            },
            *self._agent_log_tabs(log),
        ]
        return {
            "id": run["id"],
            "action_id": run["action_id"],
            "action_title": run["action_title"],
            "script": run["script"],
            "params": run["params"],
            "command": run["command_display"],
            "cwd": run["cwd"],
            "log_path": run["log_path"],
            "status": run["status"],
            "pid": run["pid"],
            "return_code": run["return_code"],
            "error": run["error"],
            "started_time": run["started_time"],
            "ended_time": run["ended_time"],
            "log": log,
            "log_tabs": log_tabs,
        }

    @staticmethod
    def _read_log_text(log_path: Path) -> str:
        if not log_path.exists():
            return ""
        try:
            return log_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return f"读取日志失败：{exc}"

    def _agent_log_tabs(self, run_log: str) -> List[Dict[str, Any]]:
        tabs: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for raw_path in self._extract_live_log_paths(run_log):
            log_path = self._safe_agent_log_path(raw_path)
            if log_path is None:
                continue
            key = os.path.normcase(str(log_path))
            if key in seen:
                continue
            seen.add(key)
            log_text = self._read_log_text(log_path)
            metadata = self._agent_log_metadata(log_text, log_path)
            tabs.append(
                {
                    "id": f"agent-{len(tabs) + 1}",
                    "title": self._agent_log_title(metadata),
                    "kind": "agent",
                    "path": str(log_path),
                    "agent": metadata.get("agent", ""),
                    "purpose": metadata.get("purpose", ""),
                    "log": log_text,
                }
            )
        return tabs

    @staticmethod
    def _extract_live_log_paths(run_log: str) -> Iterable[str]:
        for line in run_log.splitlines():
            for match in LIVE_LOG_PATH_RE.finditer(line):
                yield match.group("path").strip().strip("\"'")

    def _safe_agent_log_path(self, raw_path: str) -> Optional[Path]:
        if not raw_path:
            return None
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = self.agent_log_dir / candidate
        try:
            resolved = candidate.resolve()
            root = self.agent_log_dir.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            return None
        if not resolved.is_file():
            return None
        return resolved

    @staticmethod
    def _agent_log_metadata(log_text: str, log_path: Path) -> Dict[str, str]:
        metadata = {"agent": "", "purpose": ""}
        for line in log_text.splitlines()[:20]:
            if line.startswith("# agent:"):
                metadata["agent"] = line.split(":", 1)[1].strip()
            elif line.startswith("# purpose:"):
                metadata["purpose"] = line.split(":", 1)[1].strip()
            if metadata["agent"] and metadata["purpose"]:
                break
        if not metadata["purpose"]:
            metadata["purpose"] = log_path.stem
        return metadata

    def _agent_log_title(self, metadata: Dict[str, str]) -> str:
        purpose = metadata.get("purpose", "").strip()
        task_match = DEV_TASK_PURPOSE_RE.fullmatch(purpose)
        if task_match:
            task_id = int(task_match.group("task_id"))
            return self._task_title(task_id)
        conflict_match = CONFLICT_TASK_PURPOSE_RE.fullmatch(purpose)
        if conflict_match:
            task_id = int(conflict_match.group("task_id"))
            return f"{self._task_title(task_id)} · 冲突处理"
        return purpose or metadata.get("agent") or "Agent 日志"

    def _task_title(self, task_id: int) -> str:
        name = self._task_name(task_id)
        if name:
            return name
        return f"Task #{task_id}"

    def _task_name(self, task_id: int) -> Optional[str]:
        if not self.db_path.exists():
            return None
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _connect_readonly(self.db_path)
            row = conn.execute("SELECT name FROM task WHERE id=?", (task_id,)).fetchone()
        except (OSError, sqlite3.Error):
            return None
        finally:
            if conn is not None:
                conn.close()
        if row is None:
            return None
        name = str(row["name"] or "").strip()
        return name or None

    def _write_initial_log(self, log_path: Path, run: Dict[str, Any]) -> None:
        lines = [
            f"# run_id: {run['id']}",
            f"# action: {run['action_title']}",
            f"# script: {run['script']}",
            f"# cwd: {run['cwd']}",
            f"# command: {run['command_display']}",
            f"# started_time: {run['started_time']}",
            "",
            "===== OUTPUT =====",
            "",
        ]
        log_path.write_text("\n".join(lines), encoding="utf-8")

    def _append_log(self, run_id: str, text: str) -> None:
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return
            log_path = Path(str(run["log_path"]))
            with log_path.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(text)

    def _finish_failed_start(self, run_id: str, error: str) -> None:
        now = _utc_now()
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return
            run["status"] = "failed"
            run["error"] = error
            run["ended_time"] = now
            if self._active_run_id == run_id:
                self._active_run_id = None
        self._append_log(run_id, f"\n===== RESULT =====\nstart_error: {error}\nended_time: {now}\n")

    def _mark_stopped_tasks_failed(self, run_id: str) -> int:
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return 0
            action_id = str(run.get("action_id") or "")
            pid = run.get("pid")
            stop_candidate_pids = run.get("stop_candidate_pids") or []

        pid_values = [pid, *stop_candidate_pids]
        markers = []
        for value in pid_values:
            parsed = self._int_pid(value)
            if parsed is not None:
                markers.append(f":{parsed}:task-")

        if action_id != "go-to-work" or not markers or not self.db_path.exists():
            return 0

        from .db import Board

        board = Board(self.db_path)
        count = 0
        try:
            for task in board.list_tasks():
                operator = task.operator or ""
                if task.status != config.TaskStatus.RUNNING.value:
                    continue
                if not any(marker in operator for marker in markers):
                    continue
                board.update_task_status(task.id, config.TaskStatus.FAILED.value)
                count += 1
        except Exception as exc:
            self._append_log(run_id, f"[board-view] 标记被停止任务失败：{exc}\n")
        finally:
            board.close()
        return count

    @staticmethod
    def _int_pid(value: Any) -> Optional[int]:
        try:
            pid = int(value)
        except (TypeError, ValueError):
            return None
        return pid if pid > 0 else None

    @staticmethod
    def _add_pid(pids: List[int], seen: set[int], value: Any) -> None:
        pid = WebActionManager._int_pid(value)
        if pid is None or pid in seen:
            return
        seen.add(pid)
        pids.append(pid)

    def _stop_candidate_pids(
        self,
        log_path: Optional[Path],
        proc: Optional[subprocess.Popen[str]],
        run_pid: Optional[int],
    ) -> List[int]:
        pids: List[int] = []
        seen: set[int] = set()
        self._add_pid(pids, seen, run_pid)
        if proc is not None:
            self._add_pid(pids, seen, proc.pid)
        if log_path is None:
            return pids

        run_log = self._read_log_text(log_path)
        for match in PROCESS_PID_RE.finditer(run_log):
            self._add_pid(pids, seen, match.group("pid"))

        parent_pids: set[int] = set()
        for raw_path in self._extract_live_log_paths(run_log):
            agent_log_path = self._safe_agent_log_path(raw_path)
            if agent_log_path is None:
                continue
            metadata = self._agent_log_pid_metadata(agent_log_path)
            parent_pid = self._int_pid(metadata.get("pid"))
            if parent_pid is not None:
                parent_pids.add(parent_pid)
            for value in metadata.values():
                self._add_pid(pids, seen, value)

        if parent_pids:
            for agent_log_path in self._agent_logs_for_parent_pids(parent_pids):
                metadata = self._agent_log_pid_metadata(agent_log_path)
                for value in metadata.values():
                    self._add_pid(pids, seen, value)
        return pids

    def _agent_logs_for_parent_pids(self, parent_pids: set[int]) -> Iterable[Path]:
        try:
            log_paths = sorted(
                self.agent_log_dir.glob("*.log"),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )[:100]
        except OSError:
            return []
        matched: List[Path] = []
        for log_path in log_paths:
            metadata = self._agent_log_pid_metadata(log_path)
            pid = self._int_pid(metadata.get("pid"))
            if pid in parent_pids:
                matched.append(log_path)
        return matched

    @staticmethod
    def _agent_log_pid_metadata(log_path: Path) -> Dict[str, str]:
        metadata: Dict[str, str] = {}
        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as fh:
                for _ in range(20):
                    line = fh.readline()
                    if not line:
                        break
                    match = LOG_HEADER_PID_RE.match(line.rstrip("\n"))
                    if match:
                        metadata[match.group("key")] = match.group("pid")
        except OSError:
            return {}
        return metadata

    @staticmethod
    def _terminate_stop_candidates(
        proc: Optional[subprocess.Popen[str]],
        candidate_pids: List[int],
    ) -> List[str]:
        logs: List[str] = []
        for pid in candidate_pids:
            if proc is not None and pid == proc.pid:
                logs.append(_terminate_process_tree(proc))
            else:
                logs.append(_terminate_pid_tree(pid))
        return logs

    def _finish_stopped_run(
        self,
        run_id: str,
        now: str,
        result_fields: Iterable[str],
    ) -> None:
        failed_task_count = self._mark_stopped_tasks_failed(run_id)
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.get("status") in TERMINAL_STATUSES:
                return
            run["status"] = "stopped"
            run["ended_time"] = now
            if self._active_run_id == run_id:
                self._active_run_id = None
        fields = "\n".join(result_fields)
        if fields:
            fields += "\n"
        self._append_log(
            run_id,
            "\n===== RESULT =====\n"
            "return_code: \n"
            "stopped_by_user: true\n"
            f"{fields}"
            f"failed_running_tasks: {failed_task_count}\n"
            f"ended_time: {now}\n",
        )

    def _collect_process(self, run_id: str, proc: subprocess.Popen[str]) -> None:
        readers: List[threading.Thread] = []
        for name, pipe in (("stdout", proc.stdout), ("stderr", proc.stderr)):
            if pipe is None:
                continue
            reader = threading.Thread(
                target=self._read_pipe,
                args=(run_id, name, pipe),
                name=f"web-action-{run_id}-{name}",
                daemon=True,
            )
            reader.start()
            readers.append(reader)

        return_code = proc.wait()
        for reader in readers:
            reader.join(timeout=5)

        with self._lock:
            run = self._runs.get(run_id)
            stopped_by_user = bool(run and run.get("stop_requested"))

        failed_task_count = self._mark_stopped_tasks_failed(run_id) if stopped_by_user else 0
        status = "stopped" if stopped_by_user else ("succeeded" if return_code == 0 else "failed")
        now = _utc_now()
        with self._lock:
            run = self._runs.get(run_id)
            if run is not None and run.get("status") in TERMINAL_STATUSES:
                return
            if run is not None:
                run["status"] = status
                run["return_code"] = return_code
                run["ended_time"] = now
                if stopped_by_user:
                    run["error"] = "用户强制停止"
                if self._active_run_id == run_id:
                    self._active_run_id = None
        result = f"\n===== RESULT =====\nreturn_code: {return_code}\n"
        if stopped_by_user:
            result += f"stopped_by_user: true\nfailed_running_tasks: {failed_task_count}\n"
        result += f"ended_time: {now}\n"
        self._append_log(run_id, result)

    def _read_pipe(self, run_id: str, stream_name: str, pipe: Any) -> None:
        try:
            for line in pipe:
                self._append_log(run_id, f"[{stream_name}] {line}")
        finally:
            pipe.close()

    def _import_existing_runs(self) -> None:
        if not self.log_dir.exists():
            return
        try:
            log_paths = sorted(
                self.log_dir.glob("*.log"),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )[:50]
        except OSError:
            return

        imported: List[Dict[str, Any]] = []
        for log_path in reversed(log_paths):
            run = self._run_from_log_file(log_path)
            if run is None:
                continue
            self._runs.setdefault(str(run["id"]), run)
            imported.append(run)

        for run in reversed(imported):
            if run.get("status") in RUNNING_STATUSES:
                self._active_run_id = str(run["id"])
                break

    def _run_from_log_file(self, log_path: Path) -> Optional[Dict[str, Any]]:
        try:
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

        header = self._parse_run_log_header(log_text)
        run_id = header.get("run_id") or self._run_id_from_log_name(log_path)
        if not run_id:
            return None
        action_id = self._action_id_from_log_name(log_path, run_id)
        action = self.actions.get(action_id, {})
        result = self._parse_run_log_result(log_text)
        return {
            "id": run_id,
            "action_id": action_id,
            "action_title": header.get("action") or action.get("title") or action_id,
            "script": header.get("script") or action.get("script") or "",
            "params": {},
            "command": [],
            "command_display": header.get("command", ""),
            "cwd": header.get("cwd", ""),
            "log_path": str(log_path),
            "status": result["status"],
            "pid": None,
            "proc": None,
            "stop_requested": False,
            "stop_requested_time": None,
            "return_code": result["return_code"],
            "error": result["error"],
            "started_time": header.get("started_time") or "",
            "ended_time": result["ended_time"],
        }

    @staticmethod
    def _parse_run_log_header(log_text: str) -> Dict[str, str]:
        header: Dict[str, str] = {}
        for line in log_text.splitlines()[:20]:
            if not line.startswith("# "):
                continue
            parts = line[2:].split(":", 1)
            if len(parts) != 2:
                continue
            key, value = parts
            header[key.strip()] = value.strip()
        return header

    @staticmethod
    def _parse_run_log_result(log_text: str) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "status": "running",
            "return_code": None,
            "error": None,
            "ended_time": None,
        }
        marker = log_text.rfind("===== RESULT =====")
        if marker < 0:
            return result
        for line in log_text[marker:].splitlines():
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            key = key.strip()
            value = value.strip()
            if key == "return_code":
                try:
                    result["return_code"] = int(value)
                except ValueError:
                    result["return_code"] = None
            elif key == "start_error":
                result["error"] = value
            elif key == "ended_time":
                result["ended_time"] = value
            elif key == "stopped_by_user" and value.casefold() == "true":
                result["status"] = "stopped"
        if result["status"] == "stopped":
            return result
        if result["error"]:
            result["status"] = "failed"
        elif result["return_code"] is not None:
            result["status"] = "succeeded" if result["return_code"] == 0 else "failed"
        return result

    @staticmethod
    def _run_id_from_log_name(log_path: Path) -> Optional[str]:
        parts = log_path.stem.split("-", 2)
        if len(parts) < 2:
            return None
        return "-".join(parts[:2])

    @staticmethod
    def _action_id_from_log_name(log_path: Path, run_id: str) -> str:
        prefix = f"{run_id}-"
        stem = log_path.stem
        if stem.startswith(prefix):
            return stem[len(prefix):]
        return ""


def _clamp_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _decode_int_list(raw: str) -> List[int]:
    try:
        value = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(value, list):
        return []
    out: List[int] = []
    for item in value:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _row_text(row: sqlite3.Row, key: str, default: str = "") -> str:
    if key not in row.keys():
        return default
    return row[key] or default


def _story_from_row(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": row["name"] or "",
        "type": row["type"] or "feature",
        "depend_on_story_ids": _decode_int_list(row["depend_on_story_ids"] or "[]"),
        "desc": row["desc"] or "",
        "expected_deliverables": _row_text(row, "expected_deliverables"),
        "status": row["status"] or "",
        "operator": row["operator"] or "",
        "created_time": row["created_time"] or "",
        "updated_time": row["updated_time"] or "",
    }


def _task_from_row(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": int(row["id"]),
        "story_id": int(row["story_id"]),
        "name": row["name"] or "",
        "desc": row["desc"] or "",
        "depend_on_task_ids": _decode_int_list(row["depend_on_task_ids"] or "[]"),
        "expected_deliverables": _row_text(row, "expected_deliverables"),
        "actual_deliverables": _row_text(row, "actual_deliverables"),
        "status": row["status"] or "",
        "operator": row["operator"] or "",
        "created_time": row["created_time"] or "",
        "updated_time": row["updated_time"] or "",
    }


def _story_to_payload(story: Any) -> Dict[str, Any]:
    return {
        "id": int(story.id),
        "name": story.name or "",
        "type": story.type or "feature",
        "depend_on_story_ids": list(story.depend_on_story_ids or []),
        "desc": story.desc or "",
        "expected_deliverables": story.expected_deliverables or "",
        "status": story.status or "",
        "operator": story.operator or "",
        "created_time": story.created_time or "",
        "updated_time": story.updated_time or "",
    }


def _task_to_payload(task: Any) -> Dict[str, Any]:
    return {
        "id": int(task.id),
        "story_id": int(task.story_id),
        "name": task.name or "",
        "desc": task.desc or "",
        "depend_on_task_ids": list(task.depend_on_task_ids or []),
        "expected_deliverables": task.expected_deliverables or "",
        "actual_deliverables": task.actual_deliverables or "",
        "status": task.status or "",
        "operator": task.operator or "",
        "created_time": task.created_time or "",
        "updated_time": task.updated_time or "",
    }


def _status_counts(items: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for item in items:
        status = str(item.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    return counts


def _matches_query(item: Dict[str, Any], query: str) -> bool:
    if not query:
        return True
    fields = (
        item.get("id"),
        item.get("name"),
        item.get("desc"),
        item.get("expected_deliverables"),
        item.get("actual_deliverables"),
        item.get("status"),
        item.get("operator"),
    )
    return any(query in str(field or "").casefold() for field in fields)


def _empty_payload(
    db_path: Path,
    page: int,
    page_size: int,
    q: str,
    story_status: str,
    task_status: str,
    *,
    db_exists: bool,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "ok": error is None,
        "db_exists": db_exists,
        "db_path": str(db_path),
        "error": error,
        "generated_time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "page": 1,
        "page_size": page_size,
        "total_pages": 0,
        "total_stories": 0,
        "total_filtered_stories": 0,
        "stories": [],
        "summary": {
            "stories": {"total": 0, "by_status": {}},
            "tasks": {"total": 0, "by_status": {}},
        },
        "filters": {
            "q": q,
            "story_status": story_status,
            "task_status": task_status,
        },
        "available_filters": {
            "story_statuses": list(STORY_STATUSES),
            "task_statuses": list(TASK_STATUSES),
        },
    }


def load_board_data(
    db_path: Path,
    *,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    q: str = "",
    story_status: str = "",
    task_status: str = "",
) -> Dict[str, Any]:
    """Load a filtered, paginated board snapshot without modifying SQLite."""

    db_path = Path(db_path)
    page = _clamp_int(page, 1, 1, 1_000_000)
    page_size = _clamp_int(page_size, DEFAULT_PAGE_SIZE, 1, MAX_PAGE_SIZE)
    q = (q or "").strip()
    story_status = story_status if story_status in STORY_STATUSES else ""
    task_status = task_status if task_status in TASK_STATUSES else ""
    query = q.casefold()

    if not db_path.exists():
        return _empty_payload(
            db_path,
            page,
            page_size,
            q,
            story_status,
            task_status,
            db_exists=False,
        )

    try:
        conn = _connect_readonly(db_path)
        try:
            story_rows = conn.execute("SELECT * FROM story ORDER BY id ASC").fetchall()
            task_rows = conn.execute("SELECT * FROM task ORDER BY id ASC").fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return _empty_payload(
            db_path,
            page,
            page_size,
            q,
            story_status,
            task_status,
            db_exists=True,
            error=str(exc),
        )

    stories = [_story_from_row(row) for row in story_rows]
    tasks = [_task_from_row(row) for row in task_rows]
    tasks_by_story: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for task in tasks:
        tasks_by_story[int(task["story_id"])].append(task)

    filtered_stories: List[Dict[str, Any]] = []
    for story in stories:
        if story_status and story["status"] != story_status:
            continue

        story_tasks = tasks_by_story.get(int(story["id"]), [])
        tasks_after_status = [
            task for task in story_tasks if not task_status or task["status"] == task_status
        ]
        story_matches = _matches_query(story, query)
        tasks_matching_query = [
            task for task in tasks_after_status if _matches_query(task, query)
        ]

        if query:
            if story_matches:
                visible_tasks = tasks_after_status
            elif tasks_matching_query:
                visible_tasks = tasks_matching_query
            else:
                continue
        else:
            visible_tasks = tasks_after_status

        if task_status and not visible_tasks:
            continue

        item = dict(story)
        item["tasks"] = visible_tasks
        item["task_counts"] = _status_counts(story_tasks)
        item["task_total"] = len(story_tasks)
        item["visible_task_total"] = len(visible_tasks)
        filtered_stories.append(item)

    total_filtered = len(filtered_stories)
    total_pages = math.ceil(total_filtered / page_size) if total_filtered else 0
    if total_pages:
        page = min(page, total_pages)
    else:
        page = 1
    offset = (page - 1) * page_size
    page_stories = filtered_stories[offset : offset + page_size]

    return {
        "ok": True,
        "db_exists": True,
        "db_path": str(db_path),
        "error": None,
        "generated_time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "total_stories": total_filtered,
        "total_filtered_stories": total_filtered,
        "stories": page_stories,
        "summary": {
            "stories": {"total": len(stories), "by_status": _status_counts(stories)},
            "tasks": {"total": len(tasks), "by_status": _status_counts(tasks)},
        },
        "filters": {
            "q": q,
            "story_status": story_status,
            "task_status": task_status,
        },
        "available_filters": {
            "story_statuses": list(STORY_STATUSES),
            "task_statuses": list(TASK_STATUSES),
        },
    }


INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Boss 看板</title>
  <link rel="stylesheet" href="/app.css">
</head>
<body>
  <main class="shell">
    <header class="workspace-header">
      <div class="workspace-title">
        <p class="eyebrow">Boss Simulator</p>
        <h1>Story / Task 工作台</h1>
        <p id="db-path" class="db-path">读取中...</p>
      </div>
      <div class="header-actions">
        <span id="last-updated" class="last-updated">尚未刷新</span>
        <button id="refresh-btn" class="primary-button" type="button">刷新</button>
      </div>
    </header>

    <nav class="app-tabs" aria-label="页面入口">
      <button class="tab-button is-active" type="button" data-tab="board-panel">看板</button>
      <button class="tab-button" type="button" data-tab="actions-panel">执行脚本</button>
    </nav>

    <section id="board-panel" class="tab-panel">
      <section class="summary-grid" aria-label="看板统计">
        <div class="metric">
          <span>Stories</span>
          <strong id="story-total">0</strong>
          <small id="story-statuses">-</small>
        </div>
        <div class="metric">
          <span>Tasks</span>
          <strong id="task-total">0</strong>
          <small id="task-statuses">-</small>
        </div>
        <div class="metric">
          <span>当前结果</span>
          <strong id="filtered-total">0</strong>
          <small id="page-label">-</small>
        </div>
      </section>

      <section class="toolbar" aria-label="查询条件">
        <label class="field search-field">
          <span>搜索</span>
          <input id="search-input" type="search" placeholder="Story / Task 的 id、名称、描述、交付产物、负责人">
        </label>
        <label class="field">
          <span>Story 状态</span>
          <select id="story-status">
            <option value="">全部</option>
          </select>
        </label>
        <label class="field">
          <span>Task 状态</span>
          <select id="task-status">
            <option value="">全部</option>
          </select>
        </label>
        <label class="field short-field">
          <span>每页</span>
          <select id="page-size">
            <option>10</option>
            <option>20</option>
            <option>50</option>
            <option>100</option>
          </select>
        </label>
        <button id="clear-filters" class="ghost-button" type="button">清空筛选</button>
      </section>

      <section class="viewbar" aria-label="阅读控制">
        <div class="viewbar-copy">
          <strong>阅读模式</strong>
          <span id="view-context">等待数据</span>
        </div>
        <div class="viewbar-actions">
          <button id="expand-all" class="ghost-button" type="button">展开全部</button>
          <button id="collapse-all" class="ghost-button" type="button">收起全部</button>
        </div>
      </section>

      <div id="message" class="message" hidden>
        <div id="message-text"></div>
        <button id="message-action" class="ghost-button" type="button" hidden>清空筛选</button>
      </div>
      <section id="story-list" class="story-list" aria-live="polite"></section>

      <nav class="pager" aria-label="分页">
        <button id="prev-page" type="button">上一页</button>
        <span id="pager-text">第 0 / 0 页</span>
        <button id="next-page" type="button">下一页</button>
      </nav>

      <dialog id="edit-dialog" class="edit-dialog">
        <form id="edit-form" class="edit-form">
          <div class="edit-header">
            <h2 id="edit-title">编辑</h2>
            <button id="edit-close" class="icon-button" type="button" aria-label="关闭">×</button>
          </div>
          <div id="edit-error" class="edit-error" hidden></div>
          <label class="edit-field">
            <span>名称</span>
            <input id="edit-name" name="name" type="text" required>
          </label>
          <label class="edit-field">
            <span>状态</span>
            <select id="edit-status" name="status"></select>
          </label>
          <label class="edit-field">
            <span>描述</span>
            <textarea id="edit-desc" name="desc" rows="5"></textarea>
          </label>
          <label class="edit-field">
            <span>预期交付产物</span>
            <textarea id="edit-deliverables" name="expected_deliverables" rows="6"></textarea>
          </label>
          <div class="edit-footer">
            <button id="edit-cancel" class="ghost-button" type="button">取消</button>
            <button id="edit-save" class="primary-button" type="submit">保存</button>
          </div>
        </form>
      </dialog>
    </section>

    <section id="actions-panel" class="tab-panel" hidden>
      <div id="action-message" class="message" hidden></div>
      <section id="action-list" class="action-grid" aria-label="脚本执行入口"></section>
      <section id="run-workspace" class="run-workspace" hidden>
        <div class="run-tabs-header">
          <div>
            <strong>运行记录</strong>
            <span id="run-context">等待启动</span>
          </div>
          <button id="refresh-actions" class="ghost-button" type="button">刷新状态</button>
        </div>
        <div id="run-tab-list" class="run-tab-list" role="tablist" aria-label="运行记录"></div>
        <article id="run-detail" class="run-detail" aria-live="polite"></article>
      </section>
    </section>
  </main>
  <script>window.__BOARD_DEFAULT_PAGE_SIZE__ = __PAGE_SIZE__;</script>
  <script src="/app.js"></script>
</body>
</html>
"""


APP_CSS = """
:root {
  color-scheme: light;
  --bg: #f6f7f9;
  --panel: #ffffff;
  --panel-soft: #fbfcfd;
  --text: #151a22;
  --muted: #687384;
  --faint: #8a94a6;
  --line: #d9e0e8;
  --line-strong: #c2ccd8;
  --accent: #1d4ed8;
  --pending: #64748b;
  --running: #a16207;
  --done: #047857;
  --failed: #b42318;
  --deleted: #6b7280;
  --shadow: 0 14px 34px rgba(22, 29, 40, 0.08);
  font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
}

* {
  box-sizing: border-box;
}

body {
  margin: 0;
  background: linear-gradient(180deg, #eef3f8 0, var(--bg) 260px), var(--bg);
  color: var(--text);
}

button,
input,
select,
textarea {
  font: inherit;
}

button {
  touch-action: manipulation;
}

.shell {
  width: min(1240px, calc(100% - 32px));
  margin: 0 auto;
  padding: 26px 0 42px;
}

.workspace-header {
  display: flex;
  align-items: end;
  justify-content: space-between;
  gap: 24px;
  margin-bottom: 16px;
}

.workspace-title {
  min-width: 0;
}

.eyebrow {
  margin: 0 0 4px;
  color: var(--accent);
  font-size: 12px;
  font-weight: 700;
  line-height: 1.2;
  text-transform: uppercase;
}

h1 {
  margin: 0 0 8px;
  font-size: 30px;
  line-height: 1.15;
  letter-spacing: 0;
}

.db-path {
  margin: 0;
  color: var(--muted);
  font-size: 13px;
  word-break: break-all;
}

.header-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 10px;
  min-width: max-content;
}

.last-updated {
  color: var(--muted);
  font-size: 13px;
}

.app-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 0 0 16px;
  border-bottom: 1px solid var(--line);
}

.tab-button {
  min-height: 40px;
  border: 0;
  border-bottom: 3px solid transparent;
  background: transparent;
  color: var(--muted);
  padding: 0 14px;
  cursor: pointer;
  font-weight: 700;
}

.tab-button:hover,
.tab-button.is-active {
  color: var(--accent);
}

.tab-button.is-active {
  border-bottom-color: var(--accent);
}

.tab-panel[hidden] {
  display: none;
}

.primary-button,
.ghost-button,
.danger-button,
.pager button {
  border: 1px solid var(--line);
  min-height: 38px;
  padding: 0 14px;
  border-radius: 6px;
  cursor: pointer;
  transition: border-color 120ms ease, background-color 120ms ease, color 120ms ease, opacity 120ms ease;
}

.primary-button {
  border-color: var(--accent);
  background: var(--accent);
  color: #fff;
  font-weight: 700;
}

.ghost-button,
.danger-button,
.pager button {
  background: var(--panel);
  color: var(--text);
}

.primary-button:hover {
  background: #1644bf;
  border-color: #1644bf;
}

.ghost-button:hover,
.pager button:hover {
  border-color: var(--accent);
  color: var(--accent);
}

.danger-button {
  border-color: #fecdca;
  color: var(--failed);
  font-weight: 700;
}

.danger-button:hover {
  border-color: var(--failed);
  background: #fef3f2;
}

.icon-button {
  display: inline-grid;
  place-items: center;
  width: 34px;
  height: 34px;
  border: 1px solid var(--line);
  border-radius: 6px;
  background: #fff;
  color: var(--muted);
  cursor: pointer;
  font-size: 20px;
  line-height: 1;
}

.icon-button:hover {
  border-color: var(--accent);
  color: var(--accent);
}

.primary-button:disabled,
.ghost-button:disabled,
.danger-button:disabled,
.pager button:disabled {
  cursor: not-allowed;
  opacity: 0.45;
  color: var(--muted);
}

.summary-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 14px;
}

.metric,
.toolbar,
.viewbar,
.action-card,
.run-workspace,
.run-detail,
.story-card,
.message {
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 8px;
}

.metric {
  min-height: 112px;
  padding: 16px;
  box-shadow: 0 1px 0 rgba(22, 29, 40, 0.02);
}

.metric span,
.field span {
  display: block;
  color: var(--muted);
  font-size: 12px;
  font-weight: 700;
  margin-bottom: 6px;
}

.metric strong {
  display: block;
  font-size: 30px;
  line-height: 1.1;
  margin-bottom: 6px;
  font-variant-numeric: tabular-nums;
}

.metric small {
  color: var(--muted);
  line-height: 1.4;
}

.toolbar {
  display: grid;
  grid-template-columns: minmax(260px, 1fr) 160px 160px 112px auto;
  align-items: end;
  gap: 12px;
  padding: 14px;
  margin-bottom: 12px;
}

.field {
  min-width: 0;
}

.short-field {
  max-width: 130px;
}

input,
select,
textarea {
  width: 100%;
  min-height: 38px;
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 0 10px;
  background: #fff;
  color: var(--text);
}

textarea {
  min-height: 110px;
  padding: 9px 10px;
  line-height: 1.5;
  resize: vertical;
}

input:focus,
select:focus,
textarea:focus,
button:focus-visible {
  outline: 3px solid rgba(37, 99, 235, 0.22);
  outline-offset: 1px;
  border-color: var(--accent);
}

.viewbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 12px 14px;
  margin-bottom: 14px;
  background: var(--panel-soft);
}

.viewbar-copy {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}

.viewbar-copy strong {
  font-size: 14px;
}

.viewbar-copy span {
  color: var(--muted);
  font-size: 13px;
  line-height: 1.4;
}

.viewbar-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.action-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}

.action-card {
  display: flex;
  flex-direction: column;
  min-height: 100%;
  padding: 16px;
  box-shadow: 0 1px 0 rgba(22, 29, 40, 0.03);
}

.action-header {
  margin-bottom: 14px;
}

.action-header h2 {
  margin: 0 0 6px;
  font-size: 18px;
  line-height: 1.3;
}

.action-header p {
  margin: 0;
  color: var(--muted);
  line-height: 1.5;
}

.action-script {
  display: inline-flex;
  align-items: center;
  width: fit-content;
  max-width: 100%;
  min-height: 26px;
  margin-top: 10px;
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 0 8px;
  background: #f8fafc;
  color: var(--muted);
  font-family: ui-monospace, SFMono-Regular, Consolas, "Liberation Mono", monospace;
  font-size: 12px;
  overflow-wrap: anywhere;
}

.param-list {
  display: grid;
  gap: 12px;
  margin-bottom: 16px;
}

.param-row {
  display: grid;
  gap: 6px;
}

.param-row small {
  color: var(--muted);
  line-height: 1.45;
}

.checkbox-row {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  align-items: start;
  gap: 8px;
}

.checkbox-row input {
  width: 18px;
  min-height: 18px;
  margin-top: 2px;
}

.checkbox-row .field {
  display: grid;
  gap: 3px;
}

.action-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: auto;
}

.action-hint {
  color: var(--muted);
  font-size: 12px;
  line-height: 1.4;
}

.run-workspace {
  margin-top: 14px;
  padding: 14px;
  background: var(--panel-soft);
}

.run-tabs-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.run-tabs-header strong {
  display: block;
  font-size: 15px;
  margin-bottom: 3px;
}

.run-tabs-header span {
  color: var(--muted);
  font-size: 13px;
}

.run-tab-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}

.run-tab {
  border: 1px solid var(--line);
  border-radius: 6px;
  min-height: 34px;
  padding: 0 10px;
  background: #fff;
  color: var(--text);
  cursor: pointer;
  font-size: 13px;
}

.run-tab:hover,
.run-tab.is-active {
  border-color: var(--accent);
  color: var(--accent);
}

.run-detail {
  padding: 14px;
}

.run-detail-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
}

.run-detail h2 {
  margin: 0 0 10px;
  font-size: 18px;
  line-height: 1.3;
}

.run-detail-header h2 {
  margin: 0;
}

.stop-run-button {
  flex: 0 0 auto;
}

.run-meta {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  margin-bottom: 12px;
}

.run-meta div {
  min-width: 0;
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 9px 10px;
  background: #fff;
}

.run-meta span {
  display: block;
  margin-bottom: 4px;
  color: var(--faint);
  font-size: 12px;
  font-weight: 700;
}

.run-meta strong {
  display: block;
  color: var(--text);
  font-weight: 600;
  overflow-wrap: anywhere;
}

.run-log-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin: 0 0 8px;
}

.run-log-title {
  color: var(--muted);
  font-size: 13px;
  font-weight: 700;
}

.run-output-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 0 0 8px;
}

.run-log-tab {
  min-height: 30px;
  max-width: 260px;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 0 10px;
  background: #fff;
  color: var(--muted);
  cursor: pointer;
  font-size: 12px;
  font-weight: 700;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.run-log-tab:hover,
.run-log-tab.is-active {
  border-color: var(--accent);
  color: var(--accent);
}

.auto-scroll-toggle {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: var(--muted);
  cursor: pointer;
  font-size: 13px;
  line-height: 1.4;
}

.auto-scroll-toggle input {
  width: 18px;
  min-height: 18px;
  margin: 0;
}

.run-log {
  max-height: 460px;
  overflow: auto;
  margin: 0;
  border: 1px solid #1f2937;
  border-radius: 8px;
  padding: 12px;
  background: #101828;
  color: #e5e7eb;
  font-family: ui-monospace, SFMono-Regular, Consolas, "Liberation Mono", monospace;
  font-size: 12px;
  line-height: 1.55;
  white-space: pre-wrap;
}

.message {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 18px;
  color: var(--muted);
  margin-bottom: 14px;
}

.message.error {
  color: var(--failed);
  border-color: rgba(180, 35, 24, 0.3);
  background: #fff7f7;
}

.story-list {
  display: grid;
  gap: 12px;
}

.story-card {
  overflow: hidden;
  box-shadow: 0 1px 0 rgba(22, 29, 40, 0.03);
  transition: border-color 120ms ease, box-shadow 120ms ease;
}

.story-card.is-open {
  border-color: var(--line-strong);
  box-shadow: var(--shadow);
}

.story-card[data-status="running"] {
  border-left: 4px solid var(--running);
}

.story-card[data-status="failed"] {
  border-left: 4px solid var(--failed);
}

.story-card[data-status="done"] {
  border-left: 4px solid var(--done);
}

.story-card[data-status="pending"] {
  border-left: 4px solid var(--pending);
}

.story-card[data-status="deleted"] {
  border-left: 4px solid var(--deleted);
}

.story-card summary {
  list-style: none;
}

.story-card summary::-webkit-details-marker {
  display: none;
}

.story-header {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 14px;
  min-height: 86px;
  padding: 15px 16px;
  cursor: pointer;
}

.story-toggle {
  display: inline-grid;
  place-items: center;
  width: 28px;
  height: 28px;
  border: 1px solid var(--line);
  border-radius: 6px;
  color: var(--muted);
  font-size: 15px;
  line-height: 1;
  transition: transform 120ms ease, border-color 120ms ease, color 120ms ease;
}

details[open] .story-toggle {
  transform: rotate(90deg);
  border-color: var(--accent);
  color: var(--accent);
}

.story-id,
.task-id {
  color: var(--muted);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.story-title {
  min-width: 0;
}

.story-title h2 {
  margin: 0 0 6px;
  font-size: 18px;
  line-height: 1.35;
}

.story-title p,
.task-desc {
  margin: 0;
  color: var(--muted);
  line-height: 1.5;
  white-space: pre-wrap;
}

.story-subline,
.task-subline {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 12px;
  margin-top: 8px;
  color: var(--faint);
  font-size: 12px;
}

.story-subline span,
.task-subline span {
  min-width: 0;
  overflow-wrap: anywhere;
}

.task-desc {
  margin-top: 5px;
}

.story-meta {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 6px;
  min-width: 220px;
}

.edit-button {
  min-height: 28px;
  padding: 0 9px;
  font-size: 12px;
}

.badge {
  display: inline-flex;
  align-items: center;
  min-height: 24px;
  border-radius: 999px;
  padding: 0 9px;
  font-size: 12px;
  border: 1px solid transparent;
  white-space: nowrap;
}

.badge.neutral {
  color: var(--muted);
  background: #f8fafc;
  border-color: #e4e9f0;
}

.badge.pending {
  color: var(--pending);
  background: #f1f5f9;
  border-color: #dbe3ee;
}

.badge.running {
  color: var(--running);
  background: #fff7ed;
  border-color: #fed7aa;
}

.badge.starting {
  color: var(--running);
  background: #fff7ed;
  border-color: #fed7aa;
}

.badge.stopping {
  color: var(--running);
  background: #fff7ed;
  border-color: #fed7aa;
}

.badge.done {
  color: var(--done);
  background: #ecfdf3;
  border-color: #abefc6;
}

.badge.succeeded {
  color: var(--done);
  background: #ecfdf3;
  border-color: #abefc6;
}

.badge.failed {
  color: var(--failed);
  background: #fef3f2;
  border-color: #fecdca;
}

.badge.stopped {
  color: var(--failed);
  background: #fef3f2;
  border-color: #fecdca;
}

.badge.deleted {
  color: var(--deleted);
  background: #f3f4f6;
  border-color: #e5e7eb;
}

.story-body {
  border-top: 1px solid var(--line);
  padding: 14px 16px 16px;
  background: linear-gradient(180deg, var(--panel-soft), #fff 58px);
}

.detail-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 14px;
  font-size: 13px;
}

.detail-item {
  min-width: 0;
  padding: 10px 11px;
  border: 1px solid var(--line);
  border-radius: 6px;
  background: #fff;
}

.detail-item span {
  display: block;
  margin-bottom: 4px;
  color: var(--faint);
  font-size: 12px;
  font-weight: 700;
}

.detail-item strong {
  display: block;
  min-height: 18px;
  color: var(--text);
  font-weight: 600;
  overflow-wrap: anywhere;
}

.story-deliverables {
  margin-bottom: 14px;
}

.task-deliverables {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin-top: 12px;
}

.deliverable-block {
  min-width: 0;
  border-top: 1px solid var(--line);
  padding-top: 10px;
}

.deliverable-label {
  margin: 0 0 6px;
  color: var(--faint);
  font-size: 12px;
  font-weight: 700;
}

.deliverable-text {
  margin: 0;
  color: var(--text);
  font-family: inherit;
  font-size: 13px;
  line-height: 1.5;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.deliverable-text.is-empty {
  color: var(--muted);
}

.task-list {
  display: grid;
  gap: 8px;
}

.task-card {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  gap: 12px;
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: #fff;
}

.task-marker {
  display: inline-grid;
  place-items: center;
  width: 30px;
  height: 30px;
  border: 1px solid var(--line);
  border-radius: 999px;
  color: var(--muted);
  font-size: 12px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

.task-content {
  min-width: 0;
}

.task-title-row {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 8px;
}

.task-title-row strong {
  line-height: 1.35;
}

.task-side {
  display: grid;
  align-content: start;
  justify-items: end;
  gap: 8px;
}

.empty-tasks {
  color: var(--muted);
  padding: 14px 12px;
  border: 1px dashed var(--line-strong);
  border-radius: 8px;
  background: #fff;
}

mark {
  padding: 0 2px;
  border-radius: 3px;
  background: #fff2a8;
  color: inherit;
}

.pager {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  margin-top: 18px;
}

#pager-text {
  color: var(--muted);
  min-width: 110px;
  text-align: center;
}

.edit-dialog {
  width: min(680px, calc(100% - 24px));
  border: 1px solid var(--line-strong);
  border-radius: 8px;
  padding: 0;
  background: #fff;
  color: var(--text);
  box-shadow: var(--shadow);
}

.edit-dialog::backdrop {
  background: rgba(15, 23, 42, 0.34);
}

.edit-form {
  display: grid;
  gap: 14px;
  padding: 16px;
}

.edit-header,
.edit-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.edit-header h2 {
  margin: 0;
  font-size: 18px;
  line-height: 1.3;
}

.edit-field {
  display: grid;
  gap: 6px;
}

.edit-field span {
  color: var(--muted);
  font-size: 12px;
  font-weight: 700;
}

.edit-error {
  border: 1px solid #fecdca;
  border-radius: 6px;
  padding: 9px 10px;
  background: #fff7f7;
  color: var(--failed);
  font-size: 13px;
}

.edit-footer {
  justify-content: flex-end;
}

@media (max-width: 760px) {
  .shell {
    width: min(100% - 20px, 1180px);
    padding-top: 18px;
  }

  .workspace-header,
  .viewbar,
  .story-header {
    display: grid;
    grid-template-columns: 1fr;
    align-items: start;
  }

  .header-actions,
  .viewbar-actions {
    justify-content: flex-start;
  }

  .summary-grid,
  .toolbar,
  .action-grid,
  .run-meta,
  .detail-grid {
    grid-template-columns: 1fr;
  }

  .action-footer,
  .run-tabs-header {
    align-items: flex-start;
    flex-direction: column;
  }

  .short-field {
    max-width: none;
  }

  .message {
    align-items: flex-start;
    flex-direction: column;
  }

  .story-meta {
    justify-content: flex-start;
    min-width: 0;
  }

  .task-card {
    grid-template-columns: 1fr;
  }

  .task-side {
    justify-items: start;
  }

  .task-deliverables {
    grid-template-columns: 1fr;
  }

  .task-marker {
    width: auto;
    height: 24px;
    padding: 0 8px;
    justify-self: start;
  }
}
"""


APP_JS = """
const statusLabel = {
  pending: "待分配",
  running: "实现中",
  done: "已实现",
  failed: "执行失败",
  deleted: "已删除"
};

const runStatusLabel = {
  starting: "启动中",
  running: "运行中",
  stopping: "停止中",
  succeeded: "已完成",
  failed: "已失败",
  stopped: "已停止"
};

const editableStatuses = {
  story: ["pending", "running", "done", "deleted"],
  task: ["pending", "running", "done", "failed"]
};

const editableEntityLabel = {
  story: "Story",
  task: "Task"
};

const state = {
  page: 1,
  pageSize: Number(window.__BOARD_DEFAULT_PAGE_SIZE__ || 20),
  q: "",
  storyStatus: "",
  taskStatus: "",
  expandedStories: new Map(),
  lastStories: [],
  activeTab: "board-panel",
  actions: [],
  activeRun: null,
  runs: new Map(),
  selectedRunId: null,
  storyIndex: new Map(),
  taskIndex: new Map(),
  editing: null,
  selectedRunLogTabs: new Map(),
  runLogScrollPositions: new Map(),
  pollingRunId: null,
  pollTimer: null,
  autoScrollRunLog: true
};

const els = {
  tabButtons: document.querySelectorAll(".tab-button"),
  boardPanel: document.querySelector("#board-panel"),
  actionsPanel: document.querySelector("#actions-panel"),
  dbPath: document.querySelector("#db-path"),
  lastUpdated: document.querySelector("#last-updated"),
  viewContext: document.querySelector("#view-context"),
  storyTotal: document.querySelector("#story-total"),
  taskTotal: document.querySelector("#task-total"),
  storyStatuses: document.querySelector("#story-statuses"),
  taskStatuses: document.querySelector("#task-statuses"),
  filteredTotal: document.querySelector("#filtered-total"),
  pageLabel: document.querySelector("#page-label"),
  search: document.querySelector("#search-input"),
  storyStatus: document.querySelector("#story-status"),
  taskStatus: document.querySelector("#task-status"),
  pageSize: document.querySelector("#page-size"),
  message: document.querySelector("#message"),
  messageText: document.querySelector("#message-text"),
  messageAction: document.querySelector("#message-action"),
  storyList: document.querySelector("#story-list"),
  prev: document.querySelector("#prev-page"),
  next: document.querySelector("#next-page"),
  pagerText: document.querySelector("#pager-text"),
  refresh: document.querySelector("#refresh-btn"),
  clearFilters: document.querySelector("#clear-filters"),
  expandAll: document.querySelector("#expand-all"),
  collapseAll: document.querySelector("#collapse-all"),
  actionList: document.querySelector("#action-list"),
  actionMessage: document.querySelector("#action-message"),
  runWorkspace: document.querySelector("#run-workspace"),
  runContext: document.querySelector("#run-context"),
  runTabList: document.querySelector("#run-tab-list"),
  runDetail: document.querySelector("#run-detail"),
  refreshActions: document.querySelector("#refresh-actions"),
  editDialog: document.querySelector("#edit-dialog"),
  editForm: document.querySelector("#edit-form"),
  editTitle: document.querySelector("#edit-title"),
  editClose: document.querySelector("#edit-close"),
  editError: document.querySelector("#edit-error"),
  editName: document.querySelector("#edit-name"),
  editStatus: document.querySelector("#edit-status"),
  editDesc: document.querySelector("#edit-desc"),
  editDeliverables: document.querySelector("#edit-deliverables"),
  editCancel: document.querySelector("#edit-cancel"),
  editSave: document.querySelector("#edit-save")
};

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function highlight(value) {
  const text = String(value ?? "");
  const query = state.q.trim();
  if (!query) return escapeHtml(text);

  const needle = query.toLocaleLowerCase();
  const lower = text.toLocaleLowerCase();
  let out = "";
  let index = 0;
  while (needle.length) {
    const found = lower.indexOf(needle, index);
    if (found === -1) {
      out += escapeHtml(text.slice(index));
      break;
    }
    out += escapeHtml(text.slice(index, found));
    out += `<mark>${escapeHtml(text.slice(found, found + query.length))}</mark>`;
    index = found + query.length;
  }
  return out;
}

function badge(status, extraClass = "") {
  const value = status || "unknown";
  return `<span class="badge ${escapeHtml(value)} ${extraClass}">${escapeHtml(statusLabel[value] || value)}</span>`;
}

function runBadge(status) {
  const value = status || "unknown";
  return `<span class="badge ${escapeHtml(value)}">${escapeHtml(runStatusLabel[value] || value)}</span>`;
}

function formatCounts(counts) {
  const entries = Object.entries(counts || {});
  if (!entries.length) return "-";
  return entries
    .map(([status, count]) => `${statusLabel[status] || status}: ${count}`)
    .join(" / ");
}

function ids(values) {
  if (!values || !values.length) return "-";
  return values.map((value) => highlight(`#${value}`)).join(", ");
}

function compactText(value, fallback = "-") {
  const text = String(value ?? "").trim();
  return text || fallback;
}

function deliverableBlock(title, value, fallback = "无交付产物") {
  const text = compactText(value, fallback);
  const empty = text === fallback;
  return `
    <section class="deliverable-block">
      <div class="deliverable-label">${escapeHtml(title)}</div>
      <pre class="deliverable-text ${empty ? "is-empty" : ""}">${highlight(text)}</pre>
    </section>
  `;
}

function formatTime(value) {
  const text = compactText(value);
  if (text === "-") return text;
  return text.replace("T", " ").replace("+00:00", " UTC");
}

function hasActiveFilters() {
  return Boolean(state.q || state.storyStatus || state.taskStatus);
}

function setMessage(text, isError = false, showAction = false) {
  els.message.hidden = !text;
  els.messageText.textContent = text || "";
  els.message.classList.toggle("error", isError);
  els.messageAction.hidden = !showAction;
}

function setEditError(text) {
  els.editError.hidden = !text;
  els.editError.textContent = text || "";
}

function setEditSaving(saving) {
  els.editSave.disabled = saving;
  els.editCancel.disabled = saving;
  els.editClose.disabled = saving;
  els.editSave.textContent = saving ? "保存中..." : "保存";
}

function syncStatusOptions(select, statuses) {
  const current = select.value;
  const first = select.querySelector("option[value='']");
  select.replaceChildren(first);
  for (const status of statuses || []) {
    const option = document.createElement("option");
    option.value = status;
    option.textContent = statusLabel[status] || status;
    select.appendChild(option);
  }
  select.value = current;
}

function replaceStatusOptions(select, statuses, selectedStatus) {
  select.replaceChildren();
  for (const status of statuses || []) {
    const option = document.createElement("option");
    option.value = status;
    option.textContent = statusLabel[status] || status;
    option.selected = status === selectedStatus;
    select.appendChild(option);
  }
}

function editableEntity(kind, id) {
  const numericId = Number(id);
  if (kind === "story") {
    return state.storyIndex.get(numericId);
  }
  if (kind === "task") {
    return state.taskIndex.get(numericId);
  }
  return null;
}

function openEditDialog(kind, id) {
  const entity = editableEntity(kind, id);
  if (!entity) {
    setMessage("未找到要编辑的记录，请刷新后重试。", true);
    return;
  }
  state.editing = {kind, id: Number(entity.id)};
  els.editTitle.textContent = `编辑 ${editableEntityLabel[kind]} #${entity.id}`;
  els.editName.value = entity.name || "";
  els.editDesc.value = entity.desc || "";
  els.editDeliverables.value = entity.expected_deliverables || "";
  replaceStatusOptions(els.editStatus, editableStatuses[kind], entity.status);
  setEditError("");
  setEditSaving(false);
  if (typeof els.editDialog.showModal === "function") {
    els.editDialog.showModal();
  } else {
    els.editDialog.setAttribute("open", "");
  }
  requestAnimationFrame(() => els.editName.focus());
}

function closeEditDialog() {
  state.editing = null;
  setEditError("");
  setEditSaving(false);
  if (typeof els.editDialog.close === "function" && els.editDialog.open) {
    els.editDialog.close();
  } else {
    els.editDialog.removeAttribute("open");
  }
}

function editableEndpoint(kind, id) {
  const collection = kind === "story" ? "stories" : "tasks";
  return `/api/${collection}/${encodeURIComponent(id)}`;
}

async function saveEdit() {
  if (!state.editing) return;
  const payload = {
    name: els.editName.value,
    status: els.editStatus.value,
    desc: els.editDesc.value,
    expected_deliverables: els.editDeliverables.value
  };
  const response = await fetch(editableEndpoint(state.editing.kind, state.editing.id), {
    method: "PATCH",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)
  });
  const data = await response.json();
  if (!response.ok || !data.ok) {
    throw new Error(data.error || `HTTP ${response.status}`);
  }
}

function defaultExpandedStories(stories) {
  const active = new Set(
    stories
      .filter((story) => story.status === "running" || story.status === "failed")
      .map((story) => Number(story.id))
  );
  if (!active.size && stories.length) {
    active.add(Number(stories[0].id));
  }
  return active;
}

function shouldOpenStory(story, defaults) {
  const id = Number(story.id);
  if (state.expandedStories.has(id)) {
    return state.expandedStories.get(id);
  }
  return defaults.has(id);
}

function renderTasks(tasks) {
  if (!tasks.length) {
    return `<div class="empty-tasks">没有符合当前条件的 task。</div>`;
  }
  return `<div class="task-list">${
    tasks.map((task) => `
      <article class="task-card" data-task-id="${escapeHtml(task.id)}" data-status="${escapeHtml(task.status)}">
        <span class="task-marker">#${highlight(task.id)}</span>
        <div class="task-content">
          <div class="task-title-row">
            <strong>${highlight(task.name || "未命名 Task")}</strong>
            ${badge(task.status)}
          </div>
          <p class="task-desc">${highlight(compactText(task.desc, "无描述"))}</p>
          <div class="task-subline">
            <span>依赖：${ids(task.depend_on_task_ids)}</span>
            <span>负责人：${highlight(compactText(task.operator))}</span>
            <span>更新：${highlight(formatTime(task.updated_time))}</span>
          </div>
          <div class="task-deliverables">
            ${deliverableBlock("预期交付产物", task.expected_deliverables)}
            ${deliverableBlock("实际交付产物", task.actual_deliverables, "未回写")}
          </div>
        </div>
        <div class="task-side">
          <div class="task-id">Story #${highlight(task.story_id)}</div>
          <button class="ghost-button edit-button" type="button" data-edit-kind="task" data-edit-id="${escapeHtml(task.id)}">编辑</button>
        </div>
      </article>
    `).join("")
  }</div>`;
}

function renderStories(stories) {
  const defaults = defaultExpandedStories(stories);
  state.lastStories = stories.map((story) => Number(story.id));
  state.storyIndex.clear();
  state.taskIndex.clear();
  for (const story of stories) {
    state.storyIndex.set(Number(story.id), story);
    for (const task of story.tasks || []) {
      state.taskIndex.set(Number(task.id), task);
    }
  }
  els.storyList.innerHTML = stories.map((story) => {
    const open = shouldOpenStory(story, defaults);
    const taskSummary = `${story.visible_task_total} / ${story.task_total} tasks`;
    return `
      <article class="story-card ${open ? "is-open" : ""}" data-story-id="${escapeHtml(story.id)}" data-status="${escapeHtml(story.status)}">
        <details ${open ? "open" : ""}>
          <summary class="story-header">
            <span class="story-toggle" aria-hidden="true">›</span>
            <div class="story-title">
              <div class="story-id">#${highlight(story.id)}</div>
              <h2>${highlight(story.name || "未命名 Story")}</h2>
              <p>${highlight(compactText(story.desc, "无描述"))}</p>
              <div class="story-subline">
                <span>依赖：${ids(story.depend_on_story_ids)}</span>
                <span>负责人：${highlight(compactText(story.operator))}</span>
                <span>更新：${highlight(formatTime(story.updated_time))}</span>
              </div>
            </div>
            <div class="story-meta">
              ${badge(story.status)}
              <span class="badge neutral">${escapeHtml(story.type || "feature")}</span>
              <span class="badge neutral">${escapeHtml(taskSummary)}</span>
              <button class="ghost-button edit-button" type="button" data-edit-kind="story" data-edit-id="${escapeHtml(story.id)}">编辑</button>
            </div>
          </summary>
          <div class="story-body">
            <div class="detail-grid">
              <div class="detail-item">
                <span>Story ID</span>
                <strong>#${highlight(story.id)}</strong>
              </div>
              <div class="detail-item">
                <span>创建时间</span>
                <strong>${highlight(formatTime(story.created_time))}</strong>
              </div>
              <div class="detail-item">
                <span>更新时间</span>
                <strong>${highlight(formatTime(story.updated_time))}</strong>
              </div>
              <div class="detail-item">
                <span>Task 状态</span>
                <strong>${escapeHtml(formatCounts(story.task_counts))}</strong>
              </div>
            </div>
            <div class="story-deliverables">
              ${deliverableBlock("Story 交付产物", story.expected_deliverables)}
            </div>
            ${renderTasks(story.tasks || [])}
          </div>
        </details>
      </article>
    `;
  }).join("");

  els.storyList.querySelectorAll("details").forEach((details) => {
    details.addEventListener("toggle", () => {
      const card = details.closest(".story-card");
      const id = Number(card.dataset.storyId);
      state.expandedStories.set(id, details.open);
      card.classList.toggle("is-open", details.open);
    });
  });
}

function clearFilters() {
  state.q = "";
  state.storyStatus = "";
  state.taskStatus = "";
  state.page = 1;
  els.search.value = "";
  els.storyStatus.value = "";
  els.taskStatus.value = "";
  render();
}

function setAllExpanded(open) {
  for (const id of state.lastStories) {
    state.expandedStories.set(Number(id), open);
  }
  els.storyList.querySelectorAll("details").forEach((details) => {
    details.open = open;
    details.closest(".story-card").classList.toggle("is-open", open);
  });
}

function switchTab(tabId) {
  state.activeTab = tabId;
  for (const button of els.tabButtons) {
    button.classList.toggle("is-active", button.dataset.tab === tabId);
  }
  els.boardPanel.hidden = tabId !== "board-panel";
  els.actionsPanel.hidden = tabId !== "actions-panel";
  if (tabId === "actions-panel") {
    refreshActionState();
  }
}

function setActionMessage(text, isError = false) {
  els.actionMessage.hidden = !text;
  els.actionMessage.textContent = text || "";
  els.actionMessage.classList.toggle("error", isError);
}

function isRunActive(run) {
  return Boolean(run && (run.status === "starting" || run.status === "running" || run.status === "stopping"));
}

function paramNote(param) {
  const flag = param.flag ? `${param.flag}：` : "";
  return `${flag}${param.note || ""}`;
}

function renderParamControl(param) {
  const name = escapeHtml(param.name);
  const label = escapeHtml(param.label || param.name);
  const note = escapeHtml(paramNote(param));

  if (param.type === "choice") {
    const options = (param.choices || []).map((choice) => {
      const selected = choice === param.default ? " selected" : "";
      return `<option value="${escapeHtml(choice)}"${selected}>${escapeHtml(choice)}</option>`;
    }).join("");
    return `
      <label class="param-row">
        <span>${label}</span>
        <select name="${name}">${options}</select>
        <small>${note}</small>
      </label>
    `;
  }

  if (param.type === "bool") {
    const checked = param.default ? " checked" : "";
    return `
      <label class="param-row checkbox-row">
        <input name="${name}" type="checkbox"${checked}>
        <span class="field">
          <span>${label}</span>
          <small>${note}</small>
        </span>
      </label>
    `;
  }

  if (param.type === "path" || param.type === "text") {
    return `
      <label class="param-row">
        <span>${label}</span>
        <input name="${name}" type="text" value="${escapeHtml(param.default || "")}">
        <small>${note}</small>
      </label>
    `;
  }

  return `
    <label class="param-row">
      <span>${label}</span>
      <input name="${name}" type="number" min="${escapeHtml(param.min || 1)}" step="1" value="${escapeHtml(param.default)}">
      <small>${note}</small>
    </label>
  `;
}

function renderActionCards() {
  const active = isRunActive(state.activeRun);
  if (!state.actions.length) {
    els.actionList.innerHTML = `<div class="empty-tasks">执行入口加载中。</div>`;
    return;
  }
  els.actionList.innerHTML = state.actions.map((action) => `
    <article class="action-card">
      <div class="action-header">
        <h2>${escapeHtml(action.title)}</h2>
        <p>${escapeHtml(action.description)}</p>
        <span class="action-script">${escapeHtml(action.script)}</span>
      </div>
      <form data-action-id="${escapeHtml(action.id)}">
        <div class="param-list">
          ${(action.params || []).map(renderParamControl).join("")}
        </div>
        <div class="action-footer">
          <button class="primary-button" type="submit" ${active ? "disabled" : ""}>${escapeHtml(action.button_label)}</button>
          <span class="action-hint">${active ? "已有脚本正在运行" : "点击后在下方运行标签中查看日志"}</span>
        </div>
      </form>
    </article>
  `).join("");
}

function renderRunTabs() {
  const runs = Array.from(state.runs.values());
  els.runWorkspace.hidden = !runs.length;
  if (!runs.length) return;

  els.runContext.textContent = state.activeRun
    ? `当前运行：${state.activeRun.action_title}`
    : "没有正在运行的脚本";
  els.runTabList.innerHTML = runs.map((run) => `
    <button class="run-tab ${run.id === state.selectedRunId ? "is-active" : ""}" type="button" data-run-id="${escapeHtml(run.id)}">
      ${escapeHtml(run.action_title)} · ${escapeHtml(runStatusLabel[run.status] || run.status)}
    </button>
  `).join("");
}

function scrollRunLogToBottom() {
  const log = els.runDetail.querySelector(".run-log");
  if (!log) return;
  log.scrollTop = log.scrollHeight;
}

function runLogScrollKey(runId, logTabId) {
  return `${runId || ""}::${logTabId || ""}`;
}

function saveRunLogScrollPosition() {
  const log = els.runDetail.querySelector(".run-log");
  if (!log) return;
  state.runLogScrollPositions.set(
    runLogScrollKey(log.dataset.runId, log.dataset.logTabId),
    log.scrollTop
  );
}

function restoreRunLogScrollPosition(runId, logTabId) {
  const log = els.runDetail.querySelector(".run-log");
  if (!log) return;
  const savedTop = state.runLogScrollPositions.get(runLogScrollKey(runId, logTabId));
  if (savedTop !== undefined) {
    log.scrollTop = savedTop;
  }
}

function getRunLogTabs(run) {
  const tabs = Array.isArray(run.log_tabs) ? run.log_tabs : [];
  if (tabs.length) return tabs;
  return [{
    id: "main",
    title: "主循环输出",
    kind: "script",
    path: run.log_path || "",
    log: run.log || ""
  }];
}

function selectedRunLogTab(run, tabs) {
  const current = state.selectedRunLogTabs.get(run.id);
  const selected = tabs.find((tab) => tab.id === current) || tabs[0];
  state.selectedRunLogTabs.set(run.id, selected.id);
  return selected;
}

function renderRunLogTabButtons(run, tabs, selectedTab) {
  if (tabs.length <= 1) return "";
  return `
    <div class="run-output-tabs" role="tablist" aria-label="输出日志">
      ${tabs.map((tab) => `
        <button
          class="run-log-tab ${tab.id === selectedTab.id ? "is-active" : ""}"
          type="button"
          role="tab"
          aria-selected="${tab.id === selectedTab.id ? "true" : "false"}"
          title="${escapeHtml(tab.path || tab.title)}"
          data-run-id="${escapeHtml(run.id)}"
          data-log-tab-id="${escapeHtml(tab.id)}"
        >${escapeHtml(tab.title || tab.id)}</button>
      `).join("")}
    </div>
  `;
}

function renderRunDetail() {
  saveRunLogScrollPosition();
  if (!state.selectedRunId || !state.runs.has(state.selectedRunId)) {
    els.runDetail.innerHTML = `<div class="empty-tasks">尚未选择运行记录。</div>`;
    return;
  }
  const run = state.runs.get(state.selectedRunId);
  const logTabs = getRunLogTabs(run);
  const selectedLogTab = selectedRunLogTab(run, logTabs);
  const active = isRunActive(run);
  const stopDisabled = run.status === "stopping" ? "disabled" : "";
  const stopLabel = run.status === "stopping" ? "停止中" : "强制停止";
  const returnCode = run.return_code === null || run.return_code === undefined ? "-" : String(run.return_code);
  const pid = run.pid === null || run.pid === undefined ? "-" : String(run.pid);
  const params = Object.entries(run.params || {})
    .map(([key, value]) => `${key}=${value}`)
    .join(" / ") || "-";
  els.runDetail.innerHTML = `
    <div class="run-detail-header">
      <h2>${escapeHtml(run.action_title)} ${runBadge(run.status)}</h2>
      ${active ? `<button class="danger-button stop-run-button" type="button" data-run-id="${escapeHtml(run.id)}" ${stopDisabled}>${escapeHtml(stopLabel)}</button>` : ""}
    </div>
    <div class="run-meta">
      <div><span>Run ID</span><strong>${escapeHtml(run.id)}</strong></div>
      <div><span>PID</span><strong>${escapeHtml(pid)}</strong></div>
      <div><span>退出码</span><strong>${escapeHtml(returnCode)}</strong></div>
      <div><span>开始时间</span><strong>${escapeHtml(formatTime(run.started_time))}</strong></div>
      <div><span>结束时间</span><strong>${escapeHtml(formatTime(run.ended_time))}</strong></div>
      <div><span>参数</span><strong>${escapeHtml(params)}</strong></div>
      <div><span>工作目录</span><strong>${escapeHtml(run.cwd)}</strong></div>
      <div><span>日志文件</span><strong>${escapeHtml(run.log_path)}</strong></div>
      <div><span>命令</span><strong>${escapeHtml(run.command)}</strong></div>
    </div>
    <div class="run-log-toolbar">
      <span class="run-log-title">输出</span>
      <label class="auto-scroll-toggle">
        <input id="auto-scroll-run-log" type="checkbox" ${state.autoScrollRunLog ? "checked" : ""}>
        <span>自动滚动</span>
      </label>
    </div>
    ${renderRunLogTabButtons(run, logTabs, selectedLogTab)}
    <pre class="run-log" data-run-id="${escapeHtml(run.id)}" data-log-tab-id="${escapeHtml(selectedLogTab.id)}">${escapeHtml(selectedLogTab.log || "等待输出...")}</pre>
  `;
  if (state.autoScrollRunLog) {
    requestAnimationFrame(scrollRunLogToBottom);
  } else {
    requestAnimationFrame(() => restoreRunLogScrollPosition(run.id, selectedLogTab.id));
  }
}

function upsertRun(run) {
  if (!run || !run.id) return;
  state.runs.set(run.id, run);
  if (!state.selectedRunId) {
    state.selectedRunId = run.id;
  }
  renderRunTabs();
  renderRunDetail();
}

async function loadActions() {
  const response = await fetch("/api/actions");
  const data = await response.json();
  if (!response.ok || !data.ok) {
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  return data;
}

async function refreshActionState() {
  try {
    const data = await loadActions();
    state.actions = data.actions || [];
    state.activeRun = data.active_run || null;
    if (state.activeRun) {
      upsertRun(state.activeRun);
      pollRun(state.activeRun.id);
    }
    renderActionCards();
    renderRunTabs();
    renderRunDetail();
    setActionMessage("");
  } catch (error) {
    setActionMessage(`读取执行入口失败：${error.message}`, true);
  }
}

function collectFormParams(form, action) {
  const params = {};
  for (const param of action.params || []) {
    const control = form.elements[param.name];
    if (!control) continue;
    if (param.type === "bool") {
      params[param.name] = Boolean(control.checked);
    } else if (param.type === "int") {
      params[param.name] = Number(control.value);
    } else {
      params[param.name] = control.value;
    }
  }
  return params;
}

async function startRun(actionId, params) {
  const response = await fetch("/api/runs", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({action_id: actionId, params})
  });
  const data = await response.json();
  if (!response.ok || !data.ok) {
    if (data.active_run) {
      state.activeRun = data.active_run;
      upsertRun(data.active_run);
      pollRun(data.active_run.id);
    }
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  state.activeRun = data.run;
  state.selectedRunId = data.run.id;
  upsertRun(data.run);
  renderActionCards();
  pollRun(data.run.id);
}

async function fetchRun(runId) {
  const response = await fetch(`/api/runs/${encodeURIComponent(runId)}`);
  const data = await response.json();
  if (!response.ok || !data.ok) {
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  return data.run;
}

async function stopRun(runId) {
  const response = await fetch(`/api/runs/${encodeURIComponent(runId)}/stop`, {
    method: "POST"
  });
  const data = await response.json();
  if (!response.ok || !data.ok) {
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  state.activeRun = isRunActive(data.run) ? data.run : null;
  upsertRun(data.run);
  renderActionCards();
  return data.run;
}

function pollRun(runId) {
  if (state.pollTimer && state.pollingRunId !== runId) {
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
  state.pollingRunId = runId;

  async function tick() {
    try {
      const run = await fetchRun(runId);
      upsertRun(run);
      state.activeRun = isRunActive(run) ? run : null;
      renderActionCards();
      if (isRunActive(run)) {
        state.pollTimer = setTimeout(tick, 1500);
      } else {
        state.pollTimer = null;
        state.pollingRunId = null;
        await refreshActionState();
        await render();
      }
    } catch (error) {
      setActionMessage(`读取运行状态失败：${error.message}`, true);
      state.pollTimer = setTimeout(tick, 3000);
    }
  }

  if (!state.pollTimer) {
    tick();
  }
}

async function loadBoard() {
  const params = new URLSearchParams({
    page: String(state.page),
    page_size: String(state.pageSize),
    q: state.q,
    story_status: state.storyStatus,
    task_status: state.taskStatus
  });
  const response = await fetch(`/api/board?${params.toString()}`);
  const data = await response.json();
  if (!response.ok || !data.ok) {
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  return data;
}

async function render() {
  els.refresh.disabled = true;
  try {
    const data = await loadBoard();
    state.page = data.page || 1;
    els.dbPath.textContent = data.db_exists
      ? `SQLite: ${data.db_path}`
      : `未找到 SQLite 看板：${data.db_path}`;
    els.lastUpdated.textContent = `刷新：${formatTime(data.generated_time)}`;
    els.storyTotal.textContent = data.summary.stories.total;
    els.taskTotal.textContent = data.summary.tasks.total;
    els.storyStatuses.textContent = formatCounts(data.summary.stories.by_status);
    els.taskStatuses.textContent = formatCounts(data.summary.tasks.by_status);
    els.filteredTotal.textContent = data.total_filtered_stories;
    els.pageLabel.textContent = data.total_pages ? `第 ${data.page} / ${data.total_pages} 页` : "无结果";
    els.viewContext.textContent = data.total_pages
      ? `当前页 ${data.stories.length} 个 story，筛选结果 ${data.total_filtered_stories} 个`
      : "当前页无 story";
    els.pagerText.textContent = data.total_pages ? `第 ${data.page} / ${data.total_pages} 页` : "第 0 / 0 页";
    els.prev.disabled = data.page <= 1;
    els.next.disabled = !data.total_pages || data.page >= data.total_pages;
    syncStatusOptions(els.storyStatus, data.available_filters.story_statuses);
    syncStatusOptions(els.taskStatus, data.available_filters.task_statuses);
    renderStories(data.stories || []);
    els.clearFilters.disabled = !hasActiveFilters();
    if (!data.db_exists) {
      setMessage("尚未生成看板，请先运行步骤1：python 1_generate_stories_and_tasks.py");
    } else if (!data.total_filtered_stories) {
      setMessage("没有符合当前查询条件的 Story。", false, hasActiveFilters());
    } else {
      setMessage("");
    }
  } catch (error) {
    renderStories([]);
    setMessage(`读取看板失败：${error.message}`, true);
  } finally {
    els.refresh.disabled = false;
  }
}

function debounce(fn, wait) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), wait);
  };
}

els.pageSize.value = String(state.pageSize);
if (els.pageSize.value !== String(state.pageSize)) {
  const option = document.createElement("option");
  option.value = String(state.pageSize);
  option.textContent = String(state.pageSize);
  els.pageSize.appendChild(option);
  els.pageSize.value = String(state.pageSize);
}

els.tabButtons.forEach((button) => {
  button.addEventListener("click", () => {
    switchTab(button.dataset.tab);
  });
});

els.storyList.addEventListener("click", (event) => {
  const button = event.target.closest("[data-edit-kind]");
  if (!button) return;
  event.preventDefault();
  event.stopPropagation();
  openEditDialog(button.dataset.editKind, button.dataset.editId);
});

els.editForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  setEditError("");
  setEditSaving(true);
  try {
    await saveEdit();
    closeEditDialog();
    await render();
  } catch (error) {
    setEditError(`保存失败：${error.message}`);
    setEditSaving(false);
  }
});

els.editCancel.addEventListener("click", closeEditDialog);
els.editClose.addEventListener("click", closeEditDialog);
els.editDialog.addEventListener("click", (event) => {
  if (event.target === els.editDialog) {
    closeEditDialog();
  }
});
els.editDialog.addEventListener("close", () => {
  state.editing = null;
  setEditSaving(false);
  setEditError("");
});

els.actionList.addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const actionId = form.dataset.actionId;
  const action = state.actions.find((item) => item.id === actionId);
  if (!action) {
    setActionMessage("未找到对应的执行入口。", true);
    return;
  }
  try {
    setActionMessage("正在启动脚本...");
    await startRun(actionId, collectFormParams(form, action));
    setActionMessage("");
  } catch (error) {
    setActionMessage(`启动失败：${error.message}`, true);
    await refreshActionState();
  }
});

els.runTabList.addEventListener("click", (event) => {
  const button = event.target.closest(".run-tab");
  if (!button) return;
  state.selectedRunId = button.dataset.runId;
  renderRunTabs();
  renderRunDetail();
});

els.runDetail.addEventListener("click", async (event) => {
  const stopButton = event.target.closest(".stop-run-button");
  if (stopButton) {
    const runId = stopButton.dataset.runId;
    const ok = window.confirm("强制停止会终止脚本及其子进程，已抢占的任务会标记为 failed。确定停止吗？");
    if (!ok) return;
    stopButton.disabled = true;
    try {
      setActionMessage("正在停止脚本...");
      const run = await stopRun(runId);
      pollRun(run.id);
    } catch (error) {
      setActionMessage(`停止失败：${error.message}`, true);
      await refreshActionState();
    }
    return;
  }

  const button = event.target.closest(".run-log-tab");
  if (!button) return;
  state.selectedRunLogTabs.set(button.dataset.runId, button.dataset.logTabId);
  renderRunDetail();
});

els.runDetail.addEventListener("change", (event) => {
  if (event.target.id !== "auto-scroll-run-log") return;
  state.autoScrollRunLog = event.target.checked;
  if (state.autoScrollRunLog) {
    scrollRunLogToBottom();
  }
});

els.refreshActions.addEventListener("click", refreshActionState);

els.search.addEventListener("input", debounce(() => {
  state.q = els.search.value.trim();
  state.page = 1;
  render();
}, 180));

els.storyStatus.addEventListener("change", () => {
  state.storyStatus = els.storyStatus.value;
  state.page = 1;
  render();
});

els.taskStatus.addEventListener("change", () => {
  state.taskStatus = els.taskStatus.value;
  state.page = 1;
  render();
});

els.pageSize.addEventListener("change", () => {
  state.pageSize = Number(els.pageSize.value || 20);
  state.page = 1;
  render();
});

els.clearFilters.addEventListener("click", clearFilters);
els.messageAction.addEventListener("click", clearFilters);

els.expandAll.addEventListener("click", () => {
  setAllExpanded(true);
});

els.collapseAll.addEventListener("click", () => {
  setAllExpanded(false);
});

els.prev.addEventListener("click", () => {
  if (state.page > 1) {
    state.page -= 1;
    render();
  }
});

els.next.addEventListener("click", () => {
  state.page += 1;
  render();
});

els.refresh.addEventListener("click", render);

render();
refreshActionState();
"""


class BoardViewHandler(BaseHTTPRequestHandler):
    db_path: Path = Path(".boss/board.sqlite")
    default_page_size: int = DEFAULT_PAGE_SIZE
    action_manager: Optional[WebActionManager] = None

    server_version = "BossBoardView/1.0"

    def do_HEAD(self) -> None:
        self._handle_request(send_body=False)

    def do_GET(self) -> None:
        self._handle_request(send_body=True)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/runs":
            self._create_run()
            return
        if parsed.path.startswith("/api/runs/") and parsed.path.endswith("/stop"):
            encoded_run_id = parsed.path[len("/api/runs/") : -len("/stop")].strip("/")
            run_id = unquote(encoded_run_id).strip()
            self._stop_run(run_id)
            return
        self._method_not_allowed()

    def do_PUT(self) -> None:
        self._method_not_allowed()

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/stories/"):
            story_id = self._path_id(parsed.path, "/api/stories/")
            self._update_story(story_id)
            return
        if parsed.path.startswith("/api/tasks/"):
            task_id = self._path_id(parsed.path, "/api/tasks/")
            self._update_task(task_id)
            return
        self._method_not_allowed()

    def do_DELETE(self) -> None:
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:
        self._method_not_allowed()

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _handle_request(self, *, send_body: bool) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = INDEX_HTML.replace("__PAGE_SIZE__", str(self.default_page_size))
            self._send_text(body, "text/html; charset=utf-8", send_body=send_body)
            return
        if parsed.path == "/app.css":
            self._send_text(APP_CSS, "text/css; charset=utf-8", send_body=send_body)
            return
        if parsed.path == "/app.js":
            self._send_text(APP_JS, "application/javascript; charset=utf-8", send_body=send_body)
            return
        if parsed.path == "/api/board":
            self._send_board_json(parsed.query, send_body=send_body)
            return
        if parsed.path == "/api/actions":
            self._send_json(self._action_manager().actions_payload(), HTTPStatus.OK, send_body=send_body)
            return
        if parsed.path.startswith("/api/runs/"):
            run_id = unquote(parsed.path.removeprefix("/api/runs/")).strip()
            self._send_run_json(run_id, send_body=send_body)
            return
        self._send_json({"ok": False, "error": "not found"}, HTTPStatus.NOT_FOUND, send_body=send_body)

    def _action_manager(self) -> WebActionManager:
        manager = self.__class__.action_manager
        if manager is None:
            manager = WebActionManager()
            self.__class__.action_manager = manager
        return manager

    def _send_board_json(self, raw_query: str, *, send_body: bool) -> None:
        params = parse_qs(raw_query)
        data = load_board_data(
            self.db_path,
            page=_first(params, "page", "1"),
            page_size=_first(params, "page_size", str(self.default_page_size)),
            q=_first(params, "q", ""),
            story_status=_first(params, "story_status", ""),
            task_status=_first(params, "task_status", ""),
        )
        status = HTTPStatus.OK if data.get("ok") else HTTPStatus.INTERNAL_SERVER_ERROR
        self._send_json(data, status, send_body=send_body)

    def _send_run_json(self, run_id: str, *, send_body: bool) -> None:
        if not run_id:
            self._send_json(
                {"ok": False, "error": "missing run id"},
                HTTPStatus.NOT_FOUND,
                send_body=send_body,
            )
            return
        run = self._action_manager().get_run(run_id)
        if run is None:
            self._send_json(
                {"ok": False, "error": "run not found"},
                HTTPStatus.NOT_FOUND,
                send_body=send_body,
            )
            return
        self._send_json({"ok": True, "run": run}, HTTPStatus.OK, send_body=send_body)

    def _path_id(self, path: str, prefix: str) -> Optional[int]:
        raw_id = unquote(path.removeprefix(prefix)).strip("/")
        if not raw_id or "/" in raw_id:
            return None
        try:
            parsed = int(raw_id)
        except ValueError:
            return None
        return parsed if parsed > 0 else None

    def _editable_payload(self, statuses: Iterable[str]) -> Dict[str, str]:
        body = self._read_json_body()
        name = str(body.get("name") or "").strip()
        if not name:
            raise ActionValidationError("名称不能为空。")
        status = str(body.get("status") or "").strip()
        allowed = tuple(statuses)
        if status not in allowed:
            raise ActionValidationError(f"状态只能是：{', '.join(allowed)}。")
        return {
            "name": name,
            "desc": str(body.get("desc", "") or ""),
            "expected_deliverables": str(body.get("expected_deliverables", "") or ""),
            "status": status,
        }

    def _update_story(self, story_id: Optional[int]) -> None:
        if story_id is None:
            self._send_json({"ok": False, "error": "invalid story id"}, HTTPStatus.NOT_FOUND)
            return
        try:
            fields = self._editable_payload(STORY_STATUSES)
        except ActionValidationError as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "请求体必须是 JSON。"}, HTTPStatus.BAD_REQUEST)
            return

        if not self.db_path.exists():
            self._send_json({"ok": False, "error": "story not found"}, HTTPStatus.NOT_FOUND)
            return

        from .db import Board

        board = Board(self.db_path)
        try:
            story = board.update_story_fields(story_id, **fields)
        finally:
            board.close()
        if story is None:
            self._send_json({"ok": False, "error": "story not found"}, HTTPStatus.NOT_FOUND)
            return
        self._send_json({"ok": True, "story": _story_to_payload(story)}, HTTPStatus.OK)

    def _update_task(self, task_id: Optional[int]) -> None:
        if task_id is None:
            self._send_json({"ok": False, "error": "invalid task id"}, HTTPStatus.NOT_FOUND)
            return
        try:
            fields = self._editable_payload(TASK_STATUSES)
        except ActionValidationError as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "请求体必须是 JSON。"}, HTTPStatus.BAD_REQUEST)
            return

        if not self.db_path.exists():
            self._send_json({"ok": False, "error": "task not found"}, HTTPStatus.NOT_FOUND)
            return

        from .db import Board

        board = Board(self.db_path)
        try:
            task = board.update_task_fields(task_id, **fields)
        finally:
            board.close()
        if task is None:
            self._send_json({"ok": False, "error": "task not found"}, HTTPStatus.NOT_FOUND)
            return
        self._send_json({"ok": True, "task": _task_to_payload(task)}, HTTPStatus.OK)

    def _create_run(self) -> None:
        try:
            body = self._read_json_body()
            action_id = str(body.get("action_id", "")).strip()
            params = body.get("params", {})
            run = self._action_manager().start_run(action_id, params)
        except ActionConflictError as exc:
            self._send_json(
                {
                    "ok": False,
                    "error": "已有脚本正在运行，请等待完成后再启动新的脚本。",
                    "active_run": exc.active_run,
                },
                HTTPStatus.CONFLICT,
            )
            return
        except ActionValidationError as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "请求体必须是 JSON。"}, HTTPStatus.BAD_REQUEST)
            return
        self._send_json({"ok": True, "run": run}, HTTPStatus.CREATED)

    def _stop_run(self, run_id: str) -> None:
        if not run_id:
            self._send_json({"ok": False, "error": "missing run id"}, HTTPStatus.NOT_FOUND)
            return
        run = self._action_manager().stop_run(run_id)
        if run is None:
            self._send_json({"ok": False, "error": "run not found"}, HTTPStatus.NOT_FOUND)
            return
        self._send_json({"ok": True, "run": run}, HTTPStatus.OK)

    def _read_json_body(self) -> Dict[str, Any]:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError:
            raise ActionValidationError("Content-Length 无效。") from None
        if length < 0 or length > MAX_JSON_BODY_BYTES:
            raise ActionValidationError("请求体过大。")
        if length == 0:
            return {}
        data = self.rfile.read(length)
        value = json.loads(data.decode("utf-8"))
        if not isinstance(value, dict):
            raise ActionValidationError("请求体必须是 JSON 对象。")
        return value

    def _method_not_allowed(self) -> None:
        self._send_json(
            {"ok": False, "error": "method not allowed for this endpoint"},
            HTTPStatus.METHOD_NOT_ALLOWED,
            headers={"Allow": "GET, HEAD"},
        )

    def _send_text(
        self,
        body: str,
        content_type: str,
        *,
        status: HTTPStatus = HTTPStatus.OK,
        send_body: bool,
    ) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if send_body:
            self.wfile.write(data)

    def _send_json(
        self,
        body: Dict[str, Any],
        status: HTTPStatus,
        *,
        send_body: bool = True,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if send_body:
            self.wfile.write(data)


def _first(params: Dict[str, List[str]], key: str, default: str) -> str:
    values = params.get(key)
    if not values:
        return default
    return values[0]


def build_handler(
    db_path: Path,
    default_page_size: int = DEFAULT_PAGE_SIZE,
    *,
    action_manager: Optional[WebActionManager] = None,
):
    default_page_size = _clamp_int(default_page_size, DEFAULT_PAGE_SIZE, 1, MAX_PAGE_SIZE)

    class ConfiguredBoardViewHandler(BoardViewHandler):
        pass

    ConfiguredBoardViewHandler.db_path = Path(db_path)
    ConfiguredBoardViewHandler.default_page_size = default_page_size
    ConfiguredBoardViewHandler.action_manager = action_manager or WebActionManager()
    return ConfiguredBoardViewHandler


def create_server(
    db_path: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    page_size: int = DEFAULT_PAGE_SIZE,
    action_manager: Optional[WebActionManager] = None,
) -> ThreadingHTTPServer:
    handler = build_handler(db_path, default_page_size=page_size, action_manager=action_manager)
    return ThreadingHTTPServer((host, port), handler)
