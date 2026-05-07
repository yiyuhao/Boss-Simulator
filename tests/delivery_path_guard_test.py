#!/usr/bin/env python3
"""Regression checks for rejecting controller/submodule delivery paths."""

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
    run_git(["add", "-A"], repo)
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


class ForbiddenPathAgent:
    name = "fake"

    def run_dev(self, prompt: str, purpose: str, cwd: Path, timeout=None) -> bool:
        forbidden = cwd / "boss-simulator" / "docs" / "tech-share-ppt" / "index.html"
        forbidden.parent.mkdir(parents=True, exist_ok=True)
        forbidden.write_text("<!doctype html>\n", encoding="utf-8")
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
                name="PPT",
                type_="feature",
                depend_on_story_ids=[],
                desc="Create PPT.",
            )
            task_id = board.insert_task(
                story_id=story_id,
                name="写错控制器路径",
                desc="Should be rejected.",
                depend_on_task_ids=[],
                expected_deliverables="新增：boss-simulator/docs/tech-share-ppt/index.html",
            )
        finally:
            board.close()

        orchestrator.build_agent = lambda kind: ForbiddenPathAgent()  # type: ignore[assignment]
        code = orchestrator.run_work(agent_kind="claude", max_task_num=1, engineer_num=1)
        assert code == 1, code

        board = Board()
        try:
            task = board.get_task(task_id)
            assert task is not None
            assert task.status == "failed", task
            assert not task.actual_deliverables, task
        finally:
            board.close()

        assert not (repo / "boss-simulator" / "docs" / "tech-share-ppt" / "index.html").exists()
        assert "fake: dev-task" not in run_git(["log", "--oneline", "-n", "20"], repo)
        branch = git_ops.branch_name_for_task(task_id, "写错控制器路径")
        assert git_code(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], repo) != 0
        assert list((repo / ".boss" / "worktrees").glob("*")) == []

    print("[delivery-path-guard] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
