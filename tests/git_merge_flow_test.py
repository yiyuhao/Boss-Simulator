#!/usr/bin/env python3
"""Regression checks for rebase and merge cleanup behavior."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path


def run_git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def git_code(args: list[str], cwd: Path) -> int:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=False,
        capture_output=True,
        text=True,
    )
    return proc.returncode


def init_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    run_git(["init", "-q", "-b", "main"], repo)
    run_git(["config", "user.email", "test@local"], repo)
    run_git(["config", "user.name", "test"], repo)


def test_rebase_uses_local_base_after_remote_pull(tmp: Path) -> None:
    from boss import git_ops

    tmp.mkdir(parents=True)
    origin = tmp / "origin.git"
    repo = tmp / "target"
    run_git(["init", "-q", "--bare", str(origin)], tmp)
    init_repo(repo)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    run_git(["add", "."], repo)
    run_git(["commit", "-q", "-m", "base"], repo)
    run_git(["remote", "add", "origin", str(origin)], repo)
    run_git(["push", "-q", "-u", "origin", "main"], repo)

    task_wt = tmp / "task-worktree"
    run_git(["worktree", "add", "-q", "-b", "boss/1-task", str(task_wt), "main"], repo)
    (task_wt / "task.txt").write_text("task\n", encoding="utf-8")
    run_git(["add", "."], task_wt)
    run_git(["commit", "-q", "-m", "task"], task_wt)

    (repo / "local-base.txt").write_text("local base\n", encoding="utf-8")
    run_git(["add", "."], repo)
    run_git(["commit", "-q", "-m", "local base advance"], repo)
    local_base_head = run_git(["rev-parse", "HEAD"], repo)

    ok, status = git_ops.rebase_onto_base(task_wt, "main")
    assert ok, status
    assert git_code(["merge-base", "--is-ancestor", local_base_head, "HEAD"], task_wt) == 0


def test_failed_merge_aborts_main_worktree(tmp: Path) -> None:
    from boss import git_ops

    repo = tmp / "target"
    init_repo(repo)
    conflict = repo / "conflict.txt"
    conflict.write_text("base\n", encoding="utf-8")
    run_git(["add", "."], repo)
    run_git(["commit", "-q", "-m", "base"], repo)

    run_git(["checkout", "-q", "-b", "feature"], repo)
    conflict.write_text("feature\n", encoding="utf-8")
    run_git(["add", "."], repo)
    run_git(["commit", "-q", "-m", "feature"], repo)

    run_git(["checkout", "-q", "main"], repo)
    conflict.write_text("main\n", encoding="utf-8")
    run_git(["add", "."], repo)
    run_git(["commit", "-q", "-m", "main"], repo)

    try:
        git_ops.merge_into_base(repo, "main", "feature")
    except git_ops.GitError as exc:
        assert "git merge" in str(exc), exc
    else:
        raise AssertionError("merge conflict did not raise GitError")

    assert git_code(["rev-parse", "-q", "--verify", "MERGE_HEAD"], repo) != 0
    assert run_git(["status", "--porcelain"], repo) == ""


class NoConflictAgent:
    name = "fake"

    def run_dev(self, prompt: str, purpose: str, cwd: Path, timeout=None) -> bool:
        raise AssertionError("agent should not be needed when retry rebase is clean")


def test_final_merge_failure_rebases_worktree_and_retries(tmp: Path) -> None:
    from boss import git_ops, orchestrator
    from boss.models import Task

    repo = tmp / "target"
    init_repo(repo)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    run_git(["add", "."], repo)
    run_git(["commit", "-q", "-m", "base"], repo)

    task_wt = tmp / "task-worktree"
    branch = "boss/2-task"
    run_git(["worktree", "add", "-q", "-b", branch, str(task_wt), "main"], repo)
    (task_wt / "task.txt").write_text("task\n", encoding="utf-8")
    run_git(["add", "."], task_wt)
    run_git(["commit", "-q", "-m", "task"], task_wt)

    (repo / "local-base.txt").write_text("local base\n", encoding="utf-8")
    run_git(["add", "."], repo)
    run_git(["commit", "-q", "-m", "local base advance"], repo)
    local_base_head = run_git(["rev-parse", "HEAD"], repo)

    original_try_merge = git_ops.try_merge_into_base
    calls = 0

    def flaky_try_merge(repo_root: Path, base_branch: str, merge_branch: str):
        nonlocal calls
        calls += 1
        if calls == 1:
            return False, "simulated final merge failure"
        assert git_code(["merge-base", "--is-ancestor", local_base_head, "HEAD"], task_wt) == 0
        return original_try_merge(repo_root, base_branch, merge_branch)

    git_ops.try_merge_into_base = flaky_try_merge  # type: ignore[assignment]
    try:
        orchestrator._merge_task_branch_with_retry(
            repo,
            "main",
            branch,
            task_wt,
            Task(id=2, story_id=1, name="Task 2"),
            NoConflictAgent(),  # type: ignore[arg-type]
        )
    finally:
        git_ops.try_merge_into_base = original_try_merge  # type: ignore[assignment]

    assert calls == 2
    assert (repo / "task.txt").read_text(encoding="utf-8") == "task\n"
    assert git_code(["merge-base", "--is-ancestor", local_base_head, "HEAD"], repo) == 0
    assert git_code(["rev-parse", "-q", "--verify", "MERGE_HEAD"], repo) != 0
    assert run_git(["status", "--porcelain"], repo) == ""


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_rebase_uses_local_base_after_remote_pull(tmp / "rebase")
        test_failed_merge_aborts_main_worktree(tmp / "merge")
        test_final_merge_failure_rebases_worktree_and_retries(tmp / "merge-retry")

    print("[git-merge-flow] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
