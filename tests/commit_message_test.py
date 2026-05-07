#!/usr/bin/env python3
"""Regression check for step2 fallback task commit messages."""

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


class NoCommitAgent:
    name = "fake"

    def run_dev(self, prompt: str, purpose: str, cwd: Path, timeout=None) -> bool:
        marker = cwd / "implemented.txt"
        marker.write_text(f"{purpose}\n", encoding="utf-8")
        return True


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))

    with tempfile.TemporaryDirectory() as td:
        repo, control = setup_repo(Path(td))
        patch_config(repo, control)

        from boss import orchestrator
        from boss.db import Board

        board = Board()
        try:
            story_id = board.insert_story(
                name="肩撞特效",
                type_="feature",
                depend_on_story_ids=[],
                desc="实现肩撞技能的视觉效果。",
            )
            task_name = "实现肩撞特效"
            task_desc = "添加实际 VFX 行为。"
            task_id = board.insert_task(
                story_id=story_id,
                name=task_name,
                desc=task_desc,
                depend_on_task_ids=[],
            )
        finally:
            board.close()

        orchestrator.build_agent = lambda kind: NoCommitAgent()  # type: ignore[assignment]

        code = orchestrator.run_work(
            agent_kind="claude",
            max_task_num=1,
            engineer_num=1,
        )
        assert code == 0, code

        board = Board()
        try:
            assert board.get_task(task_id).status == "done"
        finally:
            board.close()

        log_body = run_git(["log", "--format=%B", "-n", "10"], repo)
        expected = f"{task_name}\n\n{task_desc}"
        assert expected in log_body, log_body
        assert f"[boss] task #{task_id}" not in log_body, log_body

    print("[commit-message] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
