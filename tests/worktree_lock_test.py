#!/usr/bin/env python3
"""Regression check that worker setup does not concurrently mutate git worktrees."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import time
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
    config.ensure_docs_dirs()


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
                name="Parallel setup",
                type_="feature",
                depend_on_story_ids=[],
                desc="Independent tasks should set up safely.",
            )
            task_ids = [
                board.insert_task(
                    story_id=story_id,
                    name=f"Task {idx}",
                    desc=f"Independent task {idx}.",
                    depend_on_task_ids=[],
                )
                for idx in range(1, 4)
            ]
        finally:
            board.close()

        state = {"active": 0, "max_active": 0}
        state_lock = threading.Lock()
        original_make = git_ops.make_branch_and_worktree

        def observed_make(*args, **kwargs):
            with state_lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            try:
                time.sleep(0.15)
                return original_make(*args, **kwargs)
            finally:
                with state_lock:
                    state["active"] -= 1

        orchestrator.build_agent = lambda kind: CommitAgent()  # type: ignore[assignment]
        git_ops.make_branch_and_worktree = observed_make  # type: ignore[assignment]
        try:
            code = orchestrator.run_work(
                agent_kind="claude",
                max_task_num=3,
                engineer_num=3,
            )
        finally:
            git_ops.make_branch_and_worktree = original_make  # type: ignore[assignment]

        assert code == 0, code
        assert state["max_active"] == 1, state

        board = Board()
        try:
            for task_id in task_ids:
                assert board.get_task(task_id).status == "done"
        finally:
            board.close()

    print("[worktree-lock] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
