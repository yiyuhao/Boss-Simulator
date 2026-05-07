"""路径常量与状态枚举。

约定：
- CONTROL_ROOT 是 boss-simulator 自身目录，保存 docs/、.boss/ 和看板状态。
- TARGET_ROOT 是被开发的父级项目仓库，Git worktree、分支、合并都在这里发生。

不要用 resolve() 计算 CONTROL_ROOT；Windows junction 会被解析到真实目录，
从而丢失 "boss-simulator 位于父项目内" 这个语义路径。
"""

from __future__ import annotations

import os
from enum import Enum
from pathlib import Path
from typing import Iterable, Mapping, Optional


def _literal_package_root() -> Path:
    path = Path(__file__).parent.parent
    if path.is_absolute():
        return path
    return Path.cwd() / path


def _find_git_root(start: Path) -> Optional[Path]:
    current = start if start.is_absolute() else Path.cwd() / start
    while True:
        if (current / ".git").exists():
            return current
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _path_key(path: Path) -> str:
    try:
        normalized = path.resolve()
    except OSError:
        normalized = path.absolute()
    return os.path.normcase(str(normalized))


def _find_linked_sibling_targets(control_root: Path) -> list[Path]:
    """Find sibling Git repos that expose this controller as boss-simulator/.

    This covers the common setup where the reusable controller is kept as a
    standalone sibling directory and a target project contains a junction or
    symlink named boss-simulator pointing back to it.
    """
    workspace_root = control_root.parent
    controller_key = _path_key(control_root)
    targets: list[Path] = []
    try:
        siblings = sorted(workspace_root.iterdir(), key=lambda item: item.name.casefold())
    except OSError:
        return targets

    for candidate in siblings:
        if not candidate.is_dir():
            continue
        if _path_key(candidate) == controller_key:
            continue
        if not (candidate / ".git").exists():
            continue
        embedded_controller = candidate / control_root.name
        if not embedded_controller.exists():
            continue
        if _path_key(embedded_controller) == controller_key:
            targets.append(candidate)
    return targets


CONTROL_ROOT: Path = _literal_package_root()

# Backward-compatible name used by existing knowledge/board code. It means the
# controller root, not the target project root.
PROJECT_ROOT: Path = CONTROL_ROOT


def _discover_target_root(
    control_root: Path,
    env: Optional[Mapping[str, str]] = None,
) -> tuple[Optional[Path], Optional[str], Optional[str]]:
    values = os.environ if env is None else env
    raw = values.get("BOSS_TARGET_ROOT")
    if raw:
        path = Path(raw).expanduser()
        root = path if path.is_absolute() else Path.cwd() / path
        return root, "BOSS_TARGET_ROOT", None

    parent_root = _find_git_root(control_root.parent)
    if parent_root is not None:
        return parent_root, "parent-git", None

    linked_targets = _find_linked_sibling_targets(control_root)
    if len(linked_targets) == 1:
        return linked_targets[0], "linked-sibling", None
    if len(linked_targets) > 1:
        rendered = ", ".join(str(path) for path in linked_targets)
        return None, None, f"发现多个链接到当前 boss-simulator 的目标仓库：{rendered}"
    return None, None, None


def _initial_target_root() -> tuple[Optional[Path], Optional[str], Optional[str]]:
    return _discover_target_root(CONTROL_ROOT)


TARGET_ROOT, TARGET_ROOT_SOURCE, TARGET_ROOT_ERROR = _initial_target_root()

DOCS_DIR: Path = CONTROL_ROOT / "docs"
REQ_NECCESARY_DIR: Path = DOCS_DIR / "requirement_knowledges" / "neccesary"
REQ_DOING_DIR: Path = DOCS_DIR / "requirement_knowledges" / "doing"
TECH_NECCESARY_DIR: Path = DOCS_DIR / "tech_knowledges" / "neccesary"
ARCHIVED_DIR: Path = DOCS_DIR / "archived_files"

BOSS_RUNTIME_DIR: Path = CONTROL_ROOT / ".boss"
DB_PATH: Path = BOSS_RUNTIME_DIR / "board.sqlite"
LOGS_DIR: Path = BOSS_RUNTIME_DIR / "logs"
HANDOFF_DIR: Path = BOSS_RUNTIME_DIR / "handoff"
LEGACY_WORKTREES_DIR: Path = BOSS_RUNTIME_DIR / "worktrees"
TARGET_RUNTIME_DIR: Path = (TARGET_ROOT / ".boss") if TARGET_ROOT is not None else BOSS_RUNTIME_DIR
WORKTREES_DIR: Path = TARGET_RUNTIME_DIR / "worktrees"
RUNS_DIR: Path = BOSS_RUNTIME_DIR / "runs"
MERGE_LOCK_PATH: Path = RUNS_DIR / "merge.lock"


class StoryStatus(str, Enum):
    PENDING = "pending"   # 待分配
    RUNNING = "running"   # 实现中
    DONE = "done"         # 已实现
    DELETED = "deleted"   # 已删除


class TaskStatus(str, Enum):
    PENDING = "pending"   # 待分配
    RUNNING = "running"   # 实现中
    DONE = "done"         # 已实现
    FAILED = "failed"     # 执行失败


class StoryType(str, Enum):
    FEATURE = "feature"
    BUG = "bug"


class AgentKind(str, Enum):
    CLAUDE = "claude"
    CODEX = "codex"


def ensure_runtime_dirs() -> None:
    """确保运行时目录存在。"""
    for d in (BOSS_RUNTIME_DIR, LOGS_DIR, HANDOFF_DIR, WORKTREES_DIR, RUNS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def handoff_path_for_task(task_id: int) -> Path:
    """返回控制器侧的 task handoff 文件路径。"""
    return HANDOFF_DIR / f"task-{task_id}.md"


def ensure_docs_dirs() -> None:
    """确保 docs 目录骨架存在（不创建 .gitkeep，仅创建文件夹）。"""
    for d in (REQ_NECCESARY_DIR, REQ_DOING_DIR, TECH_NECCESARY_DIR, ARCHIVED_DIR):
        d.mkdir(parents=True, exist_ok=True)


def set_target_root(path: str | Path, *, update_env: bool = True) -> Path:
    """配置被开发的目标仓库根目录。"""
    global TARGET_ROOT, TARGET_ROOT_SOURCE, TARGET_ROOT_ERROR, TARGET_RUNTIME_DIR, WORKTREES_DIR
    root = Path(path).expanduser()
    if not root.is_absolute():
        root = Path.cwd() / root
    TARGET_ROOT = root
    TARGET_ROOT_SOURCE = "explicit"
    TARGET_ROOT_ERROR = None
    TARGET_RUNTIME_DIR = root / ".boss"
    WORKTREES_DIR = TARGET_RUNTIME_DIR / "worktrees"
    if update_env:
        os.environ["BOSS_TARGET_ROOT"] = str(root)
    return root


def require_target_root() -> Path:
    """返回目标仓库根；无法从父级仓库或环境变量推导时给出明确错误。"""
    if TARGET_ROOT is not None:
        return TARGET_ROOT
    if TARGET_ROOT_ERROR:
        raise RuntimeError(
            TARGET_ROOT_ERROR
            + "。请通过 --target-root / BOSS_TARGET_ROOT 明确指定目标项目仓库。"
        )
    raise RuntimeError(
        "未能定位目标项目仓库。请从 '<项目仓库>/boss-simulator' 路径运行，"
        "或通过 --target-root / BOSS_TARGET_ROOT 指定父级项目仓库。"
    )


def target_root_source() -> str:
    """Return a short human-readable source for the active target root."""
    return TARGET_ROOT_SOURCE or "未配置"


def _norm_git_path(path: Path) -> str:
    try:
        normalized = path.absolute()
    except OSError:
        normalized = path
    return str(normalized).replace("\\", "/")


def git_safe_directories(extra: Iterable[Path | str | None] = ()) -> list[str]:
    """返回本工具子进程应信任的 Git 工作目录列表。"""
    candidates: list[Path] = [CONTROL_ROOT, WORKTREES_DIR, LEGACY_WORKTREES_DIR]
    if TARGET_ROOT is not None:
        candidates.append(TARGET_ROOT)
    for item in extra:
        if item is None:
            continue
        candidates.append(Path(item))

    out: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        rendered = _norm_git_path(path)
        key = rendered.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(rendered)
    return out


def git_safe_env(
    base_env: Optional[Mapping[str, str]] = None,
    extra: Iterable[Path | str | None] = (),
) -> dict[str, str]:
    """把 safe.directory 注入进程环境，不修改用户全局 Git 配置。"""
    env: dict[str, str] = dict(os.environ if base_env is None else base_env)
    try:
        count = int(env.get("GIT_CONFIG_COUNT", "0") or "0")
    except ValueError:
        count = 0
    for directory in git_safe_directories(extra):
        env[f"GIT_CONFIG_KEY_{count}"] = "safe.directory"
        env[f"GIT_CONFIG_VALUE_{count}"] = directory
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    return env
