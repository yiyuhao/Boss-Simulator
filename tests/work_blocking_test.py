#!/usr/bin/env python3
"""Regression checks for step2 blocked-queue diagnostics and retry behavior."""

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


def setup_repo(tmp: Path) -> tuple[Path, Path]:
    repo = tmp / "target"
    control = repo / "boss-simulator"
    control.mkdir(parents=True)
    run_git(["init", "-q", "-b", "main"], repo)
    run_git(["config", "user.email", "test@local"], repo)
    run_git(["config", "user.name", "test"], repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".boss/\nboss-simulator/.boss/\n", encoding="utf-8")
    run_git(["add", "."], repo)
    run_git(["commit", "-q", "-m", "init"], repo)
    return repo, control


def patch_config(repo: Path, control: Path) -> None:
    from boss import config

    config.CONTROL_ROOT = control
    config.PROJECT_ROOT = control
    config.TARGET_ROOT = repo
    config.TARGET_ROOT_SOURCE = "test"
    config.TARGET_ROOT_ERROR = None
    config.DOCS_DIR = control / "docs"
    config.REQ_NECCESARY_DIR = control / "docs" / "requirement_knowledges" / "neccesary"
    config.REQ_DOING_DIR = control / "docs" / "requirement_knowledges" / "doing"
    config.TECH_NECCESARY_DIR = control / "docs" / "tech_knowledges" / "neccesary"
    config.ARCHIVED_DIR = control / "docs" / "archived_files"
    config.BOSS_RUNTIME_DIR = control / ".boss"
    config.DB_PATH = control / ".boss" / "board.sqlite"
    config.LOGS_DIR = control / ".boss" / "logs"
    config.HANDOFF_DIR = control / ".boss" / "handoff"
    config.LEGACY_WORKTREES_DIR = control / ".boss" / "worktrees"
    config.TARGET_RUNTIME_DIR = repo / ".boss"
    config.WORKTREES_DIR = repo / ".boss" / "worktrees"
    config.RUNS_DIR = control / ".boss" / "runs"
    config.MERGE_LOCK_PATH = control / ".boss" / "runs" / "merge.lock"
    config.ensure_runtime_dirs()


class CommitAgent:
    name = "fake"

    def run_dev(self, prompt: str, purpose: str, cwd: Path, timeout=None) -> bool:
        marker = cwd / f"{purpose}.txt"
        marker.write_text(f"{purpose}\n", encoding="utf-8")
        run_git(["config", "user.email", "fake@local"], cwd)
        run_git(["config", "user.name", "fake"], cwd)
        run_git(["add", "-A"], cwd)
        run_git(["commit", "-q", "-m", f"fake: {purpose}"], cwd)
        return True


def setup_owner_repo(control: Path) -> None:
    run_git(["init", "-q", "-b", "main"], control)
    run_git(["config", "user.email", "owner@local"], control)
    run_git(["config", "user.name", "owner"], control)
    (control / "OWNER.md").write_text("owner\n", encoding="utf-8")
    run_git(["add", "-A"], control)
    run_git(["commit", "-q", "-m", "owner init"], control)


def assert_branch_missing(repo: Path, branch: str) -> None:
    rc = git_code(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], repo)
    assert rc != 0, branch


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))

    with tempfile.TemporaryDirectory() as td:
        repo, control = setup_repo(Path(td))
        patch_config(repo, control)

        from boss import git_ops, orchestrator
        from boss.db import Board

        board = Board()
        try:
            story_id = board.insert_story(
                name="Blocked story",
                type_="feature",
                depend_on_story_ids=[],
                desc="A story with a failed root task.",
            )
            failed_task_name = "Root failed task"
            failed_task_id = board.insert_task(
                story_id=story_id,
                name=failed_task_name,
                desc="Blocks the dependent task.",
                depend_on_task_ids=[],
                status="failed",
            )
            pending_task_id = board.insert_task(
                story_id=story_id,
                name="Dependent task",
                desc="Cannot start until root is done.",
                depend_on_task_ids=[failed_task_id],
            )
        finally:
            board.close()

        orchestrator.build_agent = lambda kind: CommitAgent()  # type: ignore[assignment]

        blocked_code = orchestrator.run_work(
            agent_kind="claude",
            max_task_num=1,
            engineer_num=1,
        )
        assert blocked_code == 1, blocked_code
        board = Board()
        try:
            assert board.get_task(failed_task_id).status == "failed"
            assert board.get_task(pending_task_id).status == "pending"
        finally:
            board.close()

        setup_owner_repo(control)
        stale_branch = git_ops.branch_name_for_task(failed_task_id, failed_task_name)
        stale_worktree = git_ops.worktree_dir_for_task(failed_task_id)
        run_git(
            ["worktree", "add", "-q", "-b", stale_branch, str(stale_worktree), "main"],
            control,
        )
        assert stale_worktree.exists(), stale_worktree

        retry_code = orchestrator.run_work(
            agent_kind="claude",
            max_task_num=1,
            engineer_num=1,
            retry_failed=True,
        )
        assert retry_code == 0, retry_code
        assert not stale_worktree.exists(), stale_worktree
        assert_branch_missing(control, stale_branch)
        assert_branch_missing(repo, stale_branch)

        empty_branch = git_ops.branch_name_for_task(88, "Empty stale directory")
        empty_worktree = git_ops.worktree_dir_for_task(88)
        run_git(["branch", empty_branch, "main"], repo)
        empty_worktree.mkdir(parents=True)
        assert list(empty_worktree.iterdir()) == []
        git_ops.cleanup_worktree(repo, empty_branch, empty_worktree)
        assert not empty_worktree.exists(), empty_worktree
        assert_branch_missing(repo, empty_branch)

        legacy_branch = git_ops.branch_name_for_task(77, "Legacy stale directory")
        legacy_worktree = git_ops.legacy_worktree_dir_for_task(77)
        run_git(
            ["worktree", "add", "-q", "-b", legacy_branch, str(legacy_worktree), "main"],
            repo,
        )
        assert legacy_worktree.exists(), legacy_worktree
        git_ops.cleanup_worktree(repo, legacy_branch, legacy_worktree)
        assert not legacy_worktree.exists(), legacy_worktree
        assert_branch_missing(repo, legacy_branch)

        board = Board()
        try:
            assert board.get_task(failed_task_id).status == "done"
            assert board.get_task(pending_task_id).status == "pending"

            dirty_story_id = board.insert_story(
                name="Dirty guard",
                type_="feature",
                depend_on_story_ids=[],
                desc="Should not start when target repo is dirty.",
            )
            dirty_task_id = board.insert_task(
                story_id=dirty_story_id,
                name="Ready but dirty",
                desc="Ready task should remain pending.",
                depend_on_task_ids=[],
            )
        finally:
            board.close()

        simulated_branch = git_ops.branch_name_for_task(99, "Simulated add failure")
        original_git = git_ops._git

        def fail_after_branch(args, cwd=None):
            if args[:2] == ["worktree", "add"]:
                original_git(["branch", simulated_branch, "main"], cwd=cwd)
                raise git_ops.GitError("simulated worktree add failure")
            return original_git(args, cwd=cwd)

        git_ops._git = fail_after_branch
        try:
            try:
                git_ops.make_branch_and_worktree(
                    repo,
                    "main",
                    99,
                    "Simulated add failure",
                )
            except git_ops.GitError as exc:
                assert "simulated worktree add failure" in str(exc), exc
            else:
                raise AssertionError("simulated worktree add failure did not raise")
        finally:
            git_ops._git = original_git
        assert_branch_missing(repo, simulated_branch)

        (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        dirty_code = orchestrator.run_work(
            agent_kind="claude",
            max_task_num=1,
            engineer_num=1,
        )
        assert dirty_code == 1, dirty_code
        board = Board()
        try:
            assert board.get_task(dirty_task_id).status == "pending"
        finally:
            board.close()

        board = Board()
        try:
            unsafe_story_id = board.insert_story(
                name="Unsafe cleanup",
                type_="feature",
                depend_on_story_ids=[],
                desc="Retry must not reset failed status when residue is unsafe.",
            )
            unsafe_task_id = board.insert_task(
                story_id=unsafe_story_id,
                name="Unsafe directory",
                desc="Plain directory is not a removable Boss worktree.",
                depend_on_task_ids=[],
                status="failed",
            )
        finally:
            board.close()
        unsafe_dir = git_ops.worktree_dir_for_task(unsafe_task_id)
        unsafe_dir.mkdir(parents=True)
        (unsafe_dir / "note.txt").write_text("not a git worktree\n", encoding="utf-8")
        unsafe_code = orchestrator.run_work(
            agent_kind="claude",
            max_task_num=1,
            engineer_num=1,
            retry_failed=True,
        )
        assert unsafe_code == 1, unsafe_code
        board = Board()
        try:
            assert board.get_task(unsafe_task_id).status == "failed"
        finally:
            board.close()

    print("[work-blocking] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
