"""git worktree 管理 + 全局合并锁。"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
from pathlib import Path
from typing import Iterable, Iterator, List, Optional, Tuple

from . import config

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class GitError(RuntimeError):
    pass


def _run(args: List[str], cwd: Optional[Path] = None) -> Tuple[int, str, str]:
    cwd_str = str(cwd) if cwd else None
    env = config.git_safe_env(extra=[cwd])
    proc = subprocess.run(
        args,
        cwd=cwd_str,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _git(args: List[str], cwd: Optional[Path] = None) -> str:
    rc, out, err = _run(["git", *args], cwd=cwd)
    if rc != 0:
        raise GitError(
            f"git {' '.join(args)} 失败 (rc={rc}): {err.strip() or out.strip()}"
        )
    return out.strip()


def _status_line_path(line: str) -> str:
    if len(line) <= 3:
        return ""
    path = line[3:]
    if " -> " in path:
        path = path.split(" -> ", 1)[1]
    return path.strip().strip('"').replace("\\", "/")


def _is_ignored_status_path(line: str, ignored_paths: Iterable[str]) -> bool:
    path = _status_line_path(line)
    if not path:
        return False
    normalized = path.casefold()
    for ignored in ignored_paths:
        ignored_norm = ignored.replace("\\", "/").strip("/").casefold()
        if not ignored_norm:
            continue
        if normalized == ignored_norm or normalized.startswith(ignored_norm + "/"):
            return True
    return False


def status_short(cwd: Path, ignored_paths: Iterable[str] = ()) -> List[str]:
    """Return git porcelain status lines, optionally filtering repo-relative paths."""
    rc, out, err = _run(["git", "status", "--porcelain"], cwd=cwd)
    if rc != 0:
        raise GitError(f"git status 失败 (rc={rc}): {err.strip() or out.strip()}")
    ignored = list(ignored_paths)
    lines = [line for line in out.splitlines() if line.strip()]
    if not ignored:
        return lines
    return [line for line in lines if not _is_ignored_status_path(line, ignored)]


def status_paths(cwd: Path, ignored_paths: Iterable[str] = ()) -> List[str]:
    """Return repo-relative paths with uncommitted changes."""
    return [
        path
        for path in (_status_line_path(line) for line in status_short(cwd, ignored_paths))
        if path
    ]


def current_branch(cwd: Path) -> str:
    return _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)


def has_remote(cwd: Path, remote: str = "origin") -> bool:
    rc, out, _ = _run(["git", "remote"], cwd=cwd)
    if rc != 0:
        return False
    return remote in {line.strip() for line in out.splitlines() if line.strip()}


def head_commit(cwd: Path) -> str:
    return _git(["rev-parse", "HEAD"], cwd=cwd)


_SLUG_RE = re.compile(r"[^a-z0-9]+")
_TASK_WORKTREE_DIR_RE = re.compile(r"task-\d+\Z")


def slugify(text: str, max_len: int = 30) -> str:
    s = _SLUG_RE.sub("-", text.lower()).strip("-")
    if not s:
        s = "task"
    return s[:max_len]


def branch_name_for_task(task_id: int, task_name: str) -> str:
    return f"boss/{task_id}-{slugify(task_name)}"


def worktree_dir_for_task(task_id: int) -> Path:
    return config.WORKTREES_DIR / f"task-{task_id}"


def legacy_worktree_dir_for_task(task_id: int) -> Path:
    return config.LEGACY_WORKTREES_DIR / f"task-{task_id}"


def worktree_dirs_for_task(task_id: int) -> List[Path]:
    out = [worktree_dir_for_task(task_id)]
    legacy = legacy_worktree_dir_for_task(task_id)
    if not _same_path(out[0], legacy):
        out.append(legacy)
    return out


def _is_managed_branch(branch: str) -> bool:
    return re.fullmatch(r"boss/\d+-[a-z0-9-]+", branch or "") is not None


def _is_managed_worktree_path(worktree_dir: Path) -> bool:
    roots = [config.WORKTREES_DIR, config.LEGACY_WORKTREES_DIR]
    try:
        candidate = worktree_dir.absolute()
    except OSError:
        return False
    if _TASK_WORKTREE_DIR_RE.fullmatch(candidate.name) is None:
        return False
    for root_path in roots:
        try:
            candidate.relative_to(root_path.absolute())
            return True
        except ValueError:
            continue
    return False


def _branch_exists(repo_root: Path, branch: str) -> bool:
    rc, _, _ = _run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=repo_root,
    )
    return rc == 0


def _branch_exists_in_git_dir(git_dir: Path, branch: str) -> bool:
    rc, _, _ = _run(
        [
            "git",
            "--git-dir",
            str(git_dir),
            "show-ref",
            "--verify",
            "--quiet",
            f"refs/heads/{branch}",
        ],
    )
    return rc == 0


def _same_path(a: Path, b: Path) -> bool:
    try:
        left = a.resolve()
        right = b.resolve()
    except OSError:
        left = a.absolute()
        right = b.absolute()
    return os.path.normcase(str(left)) == os.path.normcase(str(right))


def _has_root_git_metadata(worktree_dir: Path) -> bool:
    git_path = worktree_dir / ".git"
    return git_path.exists() or git_path.is_symlink()


def _remove_if_empty_dir(path: Path) -> bool:
    if not path.is_dir():
        return False
    try:
        next(path.iterdir())
    except StopIteration:
        try:
            path.rmdir()
        except OSError as exc:
            raise GitError(f"删除空残留 worktree 目录失败: {path}: {exc}") from exc
        return True
    except OSError as exc:
        raise GitError(f"检查残留 worktree 目录是否为空失败: {path}: {exc}") from exc
    return False


def _delete_managed_branch(repo_root: Path, branch: str, *, strict: bool = False) -> None:
    if not _is_managed_branch(branch) or not _branch_exists(repo_root, branch):
        return
    rc, out, err = _run(["git", "branch", "-D", branch], cwd=repo_root)
    if strict and rc != 0:
        raise GitError(
            f"git branch -D {branch} 失败 (rc={rc}): {err.strip() or out.strip()}"
        )


def _delete_managed_branch_in_git_dir(
    git_dir: Path,
    branch: str,
    *,
    strict: bool = False,
) -> None:
    if not _is_managed_branch(branch) or not _branch_exists_in_git_dir(git_dir, branch):
        return
    rc, out, err = _run(["git", "--git-dir", str(git_dir), "branch", "-D", branch])
    if strict and rc != 0:
        raise GitError(
            f"git --git-dir {git_dir} branch -D {branch} 失败 (rc={rc}): "
            f"{err.strip() or out.strip()}"
        )


def _worktree_current_branch(worktree_dir: Path) -> str:
    rc, out, err = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=worktree_dir)
    if rc != 0:
        raise GitError(
            f"无法识别残留 worktree 的当前分支: {worktree_dir} "
            f"(rc={rc}): {err.strip() or out.strip()}"
        )
    return out.strip()


def _worktree_top_level(worktree_dir: Path) -> Path:
    rc, out, err = _run(["git", "rev-parse", "--show-toplevel"], cwd=worktree_dir)
    if rc != 0:
        raise GitError(
            f"无法识别残留 worktree 的 Git 顶层目录: {worktree_dir} "
            f"(rc={rc}): {err.strip() or out.strip()}"
        )
    top_level = Path(out.strip())
    if not top_level.is_absolute():
        top_level = worktree_dir / top_level
    return top_level


def _worktree_common_git_dir(worktree_dir: Path) -> Path:
    rc, out, err = _run(["git", "rev-parse", "--git-common-dir"], cwd=worktree_dir)
    if rc != 0:
        raise GitError(
            f"无法识别残留 worktree 的 Git 元数据目录: {worktree_dir} "
            f"(rc={rc}): {err.strip() or out.strip()}"
        )
    common_git_dir = Path(out.strip())
    if not common_git_dir.is_absolute():
        common_git_dir = worktree_dir / common_git_dir
    return common_git_dir


def _remove_managed_worktree_path(
    repo_root: Path,
    branch: str,
    worktree_dir: Path,
) -> Optional[Path]:
    if not _is_managed_worktree_path(worktree_dir):
        raise GitError(f"拒绝清理非托管 worktree 路径: {worktree_dir}")
    if not _is_managed_branch(branch):
        raise GitError(f"拒绝清理非托管分支对应的 worktree: {branch}")

    rc, out, err = _run(
        ["git", "worktree", "remove", "--force", str(worktree_dir)],
        cwd=repo_root,
    )
    if not worktree_dir.exists():
        return None

    if _remove_if_empty_dir(worktree_dir):
        return None

    if rc == 0:
        raise GitError(f"git worktree remove 返回成功但路径仍存在: {worktree_dir}")

    if not _has_root_git_metadata(worktree_dir):
        raise GitError(
            f"残留路径不是可确认归属的 Git worktree，拒绝自动清理: "
            f"path={worktree_dir}; target-remove-error={err.strip() or out.strip()}"
        )

    top_level = _worktree_top_level(worktree_dir)
    if not _same_path(top_level, worktree_dir):
        raise GitError(
            f"残留路径 Git 顶层不匹配，拒绝自动清理: path={worktree_dir} "
            f"top_level={top_level}; target-remove-error={err.strip() or out.strip()}"
        )

    owner_branch = _worktree_current_branch(worktree_dir)
    if owner_branch != branch:
        raise GitError(
            f"残留 worktree 分支不匹配，拒绝自动清理: path={worktree_dir} "
            f"actual={owner_branch} expected={branch}; "
            f"target-remove-error={err.strip() or out.strip()}"
        )

    owner_git_dir = _worktree_common_git_dir(worktree_dir)
    rc_owner, out_owner, err_owner = _run(
        [
            "git",
            "--git-dir",
            str(owner_git_dir),
            "worktree",
            "remove",
            "--force",
            str(worktree_dir),
        ],
    )
    if rc_owner != 0:
        raise GitError(
            f"按归属仓库清理残留 worktree 失败: path={worktree_dir} "
            f"git_dir={owner_git_dir} (rc={rc_owner}): "
            f"{err_owner.strip() or out_owner.strip()}"
        )
    if worktree_dir.exists():
        raise GitError(f"按归属仓库清理后路径仍存在: {worktree_dir}")
    return owner_git_dir


def make_branch_and_worktree(
    repo_root: Path,
    base_branch: str,
    task_id: int,
    task_name: str,
) -> Tuple[str, Path]:
    """创建 boss/<task_id>-<slug> 分支与对应 worktree。返回 (branch, worktree_dir)。"""
    branch = branch_name_for_task(task_id, task_name)
    worktree_dir = worktree_dir_for_task(task_id)
    worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    for candidate in worktree_dirs_for_task(task_id):
        # 之前残留则强制清理
        if candidate.exists():
            cleanup_worktree(repo_root, branch, candidate)
    if worktree_dir.exists():
        raise GitError(f"worktree 残留路径仍存在，无法创建新任务 worktree: {worktree_dir}")
    # 若同名分支已存在（老残留），删除后再建
    _delete_managed_branch(repo_root, branch, strict=True)

    try:
        _git(
            ["worktree", "add", "-b", branch, str(worktree_dir), base_branch],
            cwd=repo_root,
        )
    except GitError as exc:
        try:
            _delete_managed_branch(repo_root, branch, strict=True)
        except GitError as cleanup_error:
            raise GitError(f"{exc}; 创建失败后的分支清理也失败: {cleanup_error}") from exc
        raise
    return branch, worktree_dir


def worktree_has_new_commits(worktree_dir: Path, base_branch: str) -> bool:
    """worktree 相对 base_branch 是否有新提交。"""
    rc, out, _ = _run(
        ["git", "rev-list", "--count", f"{base_branch}..HEAD"], cwd=worktree_dir
    )
    if rc != 0:
        return False
    try:
        return int(out.strip()) > 0
    except ValueError:
        return False


def changed_paths_since(worktree_dir: Path, base_branch: str) -> List[str]:
    """Return repo-relative paths changed by commits after base_branch."""
    rc, out, err = _run(
        ["git", "diff", "--name-only", f"{base_branch}..HEAD"],
        cwd=worktree_dir,
    )
    if rc != 0:
        raise GitError(
            f"git diff --name-only {base_branch}..HEAD 失败 (rc={rc}): "
            f"{err.strip() or out.strip()}"
        )
    return [line.strip().replace("\\", "/") for line in out.splitlines() if line.strip()]


def changed_name_status_since(worktree_dir: Path, base_branch: str) -> List[Tuple[str, str]]:
    """Return (status, path) pairs changed by commits after base_branch."""
    rc, out, err = _run(
        ["git", "diff", "--name-status", f"{base_branch}..HEAD"],
        cwd=worktree_dir,
    )
    if rc != 0:
        raise GitError(
            f"git diff --name-status {base_branch}..HEAD 失败 (rc={rc}): "
            f"{err.strip() or out.strip()}"
        )
    changes: List[Tuple[str, str]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0].strip()
        path = parts[-1].strip().replace("\\", "/")
        if path:
            changes.append((status, path))
    return changes


def _gitlink_paths_from_raw(raw: str) -> List[str]:
    paths: List[str] = []
    for line in raw.splitlines():
        meta, sep, path_part = line.partition("\t")
        if not sep:
            continue
        parts = meta.split()
        if len(parts) < 5:
            continue
        old_mode = parts[0].lstrip(":")
        new_mode = parts[1]
        if old_mode != "160000" and new_mode != "160000":
            continue
        path = path_part.split("\t")[-1].strip().replace("\\", "/")
        if path:
            paths.append(path)
    return paths


def changed_gitlink_paths(worktree_dir: Path, base_branch: str) -> List[str]:
    """Return paths whose changes involve a gitlink/submodule entry."""
    commands = [
        ["diff", "--raw", f"{base_branch}..HEAD"],
        ["diff", "--cached", "--raw"],
        ["diff", "--raw"],
    ]
    out: List[str] = []
    seen: set[str] = set()
    for args in commands:
        rc, stdout, err = _run(["git", *args], cwd=worktree_dir)
        if rc != 0:
            raise GitError(
                f"git {' '.join(args)} 失败 (rc={rc}): {err.strip() or stdout.strip()}"
            )
        for path in _gitlink_paths_from_raw(stdout):
            if path in seen:
                continue
            seen.add(path)
            out.append(path)
    return out


def auto_commit_pending_changes(worktree_dir: Path, message: str) -> bool:
    """如果 worktree 有未提交改动，则自动 add+commit。返回是否产生了新 commit。"""
    rc, out, _ = _run(["git", "status", "--porcelain"], cwd=worktree_dir)
    if rc != 0 or not out.strip():
        return False
    _git(["add", "-A"], cwd=worktree_dir)
    rc2, out2, _ = _run(
        ["git", "diff", "--cached", "--name-only"], cwd=worktree_dir
    )
    if rc2 != 0 or not out2.strip():
        return False
    # 配置一次性 user 信息（如果用户全局没配置，避免 commit 失败）
    rc_n, _, _ = _run(["git", "config", "user.name"], cwd=worktree_dir)
    if rc_n != 0:
        _git(["config", "user.name", "boss-simulator"], cwd=worktree_dir)
    rc_e, _, _ = _run(["git", "config", "user.email"], cwd=worktree_dir)
    if rc_e != 0:
        _git(
            ["config", "user.email", "boss-simulator@local"], cwd=worktree_dir
        )
    _git(["commit", "-m", message], cwd=worktree_dir)
    return True


def rebase_onto_base(worktree_dir: Path, base_branch: str) -> Tuple[bool, str]:
    """在 worktree 中 rebase base_branch（先 fetch origin，存在时）。

    返回 (是否成功, 失败时的 git status 文本)。
    """
    if has_remote(worktree_dir):
        _run(["git", "fetch", "origin", base_branch], cwd=worktree_dir)
        rc, out, err = _run(
            ["git", "pull", "--rebase", "origin", base_branch], cwd=worktree_dir
        )
        if rc != 0 and rebase_in_progress(worktree_dir):
            _, status_out, _ = _run(["git", "status"], cwd=worktree_dir)
            return False, status_out or err.strip() or out.strip()
    rc, out, err = _run(["git", "rebase", base_branch], cwd=worktree_dir)
    if rc == 0:
        return True, ""
    _, status_out, _ = _run(["git", "status"], cwd=worktree_dir)
    return False, status_out or err.strip() or out.strip()


def abort_rebase(worktree_dir: Path) -> None:
    _run(["git", "rebase", "--abort"], cwd=worktree_dir)


def rebase_in_progress(worktree_dir: Path) -> bool:
    for state_dir in ("rebase-merge", "rebase-apply"):
        rc, out, _ = _run(
            ["git", "rev-parse", "--git-path", state_dir],
            cwd=worktree_dir,
        )
        if rc != 0 or not out.strip():
            continue
        path = Path(out.strip())
        if not path.is_absolute():
            path = worktree_dir / path
        if path.exists():
            return True
    return False


def abort_merge(repo_root: Path) -> Tuple[int, str, str]:
    return _run(["git", "merge", "--abort"], cwd=repo_root)


def merge_in_progress(repo_root: Path) -> bool:
    rc, _, _ = _run(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        cwd=repo_root,
    )
    return rc == 0


def try_merge_into_base(
    repo_root: Path,
    base_branch: str,
    branch: str,
) -> Tuple[bool, str]:
    """把 worktree 的 branch 合入 repo_root 的 base_branch（必须保证 repo_root 当前在 base_branch）。"""
    cur = current_branch(repo_root)
    if cur != base_branch:
        _git(["checkout", base_branch], cwd=repo_root)
    args = [
        "merge",
        "--no-ff",
        "-m",
        f"Merge {branch} into {base_branch}",
        branch,
    ]
    rc, out, err = _run(["git", *args], cwd=repo_root)
    if rc == 0:
        return True, ""
    abort_note = ""
    if merge_in_progress(repo_root):
        abort_rc, abort_out, abort_err = abort_merge(repo_root)
        if abort_rc != 0:
            abort_note = (
                f"; git merge --abort 也失败 (rc={abort_rc}): "
                f"{abort_err.strip() or abort_out.strip()}"
            )
    return (
        False,
        f"git {' '.join(args)} 失败 (rc={rc}): {err.strip() or out.strip()}"
        f"{abort_note}",
    )


def merge_into_base(repo_root: Path, base_branch: str, branch: str) -> None:
    ok, status = try_merge_into_base(repo_root, base_branch, branch)
    if ok:
        return
    raise GitError(status)


def cleanup_worktree(repo_root: Path, branch: str, worktree_dir: Path) -> None:
    owner_git_dir: Optional[Path] = None
    if worktree_dir.exists():
        owner_git_dir = _remove_managed_worktree_path(repo_root, branch, worktree_dir)
    _delete_managed_branch(repo_root, branch)
    if owner_git_dir is not None:
        _delete_managed_branch_in_git_dir(owner_git_dir, branch)


@contextlib.contextmanager
def merge_lock() -> Iterator[None]:
    """跨进程/线程的全局合并锁：基于 .boss/runs/merge.lock。"""
    config.ensure_runtime_dirs()
    fp = open(config.MERGE_LOCK_PATH, "a+b")
    try:
        _lock_file(fp)
        try:
            yield
        finally:
            _unlock_file(fp)
    finally:
        fp.close()


def _lock_file(fp) -> None:
    if os.name == "nt":
        fp.seek(0, os.SEEK_END)
        if fp.tell() == 0:
            fp.write(b"\0")
            fp.flush()
        fp.seek(0)
        msvcrt.locking(fp.fileno(), msvcrt.LK_LOCK, 1)
        return
    fcntl.flock(fp.fileno(), fcntl.LOCK_EX)


def _unlock_file(fp) -> None:
    if os.name == "nt":
        fp.seek(0)
        msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
        return
    fcntl.flock(fp.fileno(), fcntl.LOCK_UN)


def get_repo_root(start: Path) -> Path:
    """从 start 向上找 .git，返回仓库根。若不在仓库内抛错。"""
    return Path(_git(["rev-parse", "--show-toplevel"], cwd=start))
