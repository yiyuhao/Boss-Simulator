#!/usr/bin/env python3
"""端到端冒烟测试（不调真实 AI）。

做的事：
1. 在临时目录创建一个 git 仓库（作为"用户项目"）。
2. 把 boss-simulator 当前目录的 boss/ 包通过 sys.path 引入。
3. monkey-patch boss.config 中的所有路径常量到临时目录。
4. monkey-patch boss.ai_agent.build_agent 返回 FakeAgent，按 purpose 返回伪造响应。
5. 调用 run_split / run_work，断言 SQLite 看板和 worktree 生命周期正确。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional


def run_git(args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def setup_repo(tmp: Path) -> tuple[Path, Path]:
    repo = tmp / "user_project"
    repo.mkdir()
    control = repo / "boss-simulator"
    control.mkdir()
    run_git(["init", "-q", "-b", "main"], cwd=repo)
    run_git(["config", "user.email", "test@local"], cwd=repo)
    run_git(["config", "user.name", "test"], cwd=repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".boss/\nboss-simulator/.boss/\n", encoding="utf-8")
    run_git(["add", "."], cwd=repo)
    run_git(["commit", "-q", "-m", "init"], cwd=repo)
    return repo, control


def patch_config(repo: Path, control: Path):
    """把 boss.config 中的路径常量重定向到临时控制器和目标仓库。"""
    from boss import config

    config.CONTROL_ROOT = control
    config.PROJECT_ROOT = control
    config.TARGET_ROOT = repo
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

    # 写入示例 doing 文档
    config.ensure_docs_dirs()
    (config.REQ_DOING_DIR / "feature_a.md").write_text(
        "# 用户登录\n\n用户希望能用邮箱+密码登录。\n", encoding="utf-8"
    )
    (config.REQ_NECCESARY_DIR / "domain.md").write_text(
        "# 领域名词\n\n用户：系统的最终使用者。\n", encoding="utf-8"
    )


class FakeAgent:
    name = "claude"

    def __init__(self):
        self.dev_call_count = 0
        self.structured_prompts: list[tuple[str, str]] = []
        self.dev_prompts: list[tuple[str, str]] = []

    def run_structured(self, prompt: str, purpose: str, cwd=None) -> dict:
        self.structured_prompts.append((purpose, prompt))
        if purpose == "split-story":
            return {
                "new_stories": [
                    {
                        "name": "邮箱密码登录",
                        "type": "feature",
                        "depend_on_story_indexes": [],
                        "desc": "用户用邮箱+密码登录系统。",
                        "expected_deliverables": "用户可以完成邮箱密码登录。",
                    },
                    {
                        "name": "登录后的个人信息展示",
                        "type": "feature",
                        "depend_on_story_indexes": [0],
                        "desc": "用户登录后可以看到自己的基础信息。",
                        "expected_deliverables": "登录用户可以看到个人信息。",
                    }
                ]
            }
        if purpose.startswith("split-task-story-"):
            return {
                "is_story_done": False,
                "completed_task_indexes": [],
                "tasks": [
                    {
                        "name": "实现登录接口",
                        "desc": "新增 POST /login 接口",
                        "depend_on_task_indexes": [],
                        "expected_deliverables": "## 改动文件\n\n登录接口实现。",
                    },
                    {
                        "name": "登录接口集成测试",
                        "desc": "覆盖正常/异常路径",
                        "depend_on_task_indexes": [0],
                        "expected_deliverables": "## 改动文件\n\n登录接口测试。",
                    },
                ],
            }
        raise AssertionError(f"unexpected purpose: {purpose}")

    def run_dev(self, prompt: str, purpose: str, cwd: Path, timeout=None) -> bool:
        self.dev_prompts.append((purpose, prompt))
        assert (cwd / "README.md").is_file(), f"agent cwd is not the target project worktree: {cwd}"
        # 模拟 agent 实际写文件并提交
        self.dev_call_count += 1
        marker = cwd / f"task_marker_{self.dev_call_count}.txt"
        marker.write_text(f"done by fake agent: {purpose}\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=str(cwd), check=True, capture_output=True)
        # 配置一次性 user 信息（用全局可能不存在的情况）
        for key, val in [("user.email", "fake@local"), ("user.name", "fake")]:
            subprocess.run(["git", "config", key, val], cwd=str(cwd), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", f"fake: {purpose}"],
            cwd=str(cwd),
            check=True,
            capture_output=True,
        )
        return True


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        repo, control = setup_repo(tmp)

        patch_config(repo, control)

        # 替换 build_agent 为 FakeAgent 工厂
        from boss import ai_agent, orchestrator
        fake = FakeAgent()
        ai_agent.build_agent = lambda kind: fake  # type: ignore
        orchestrator.build_agent = lambda kind: fake  # type: ignore

        print(f"[smoke] 临时仓库 {repo}")

        # 步骤1
        print("[smoke] run_split ...")
        orchestrator.run_split(agent_kind="claude", engineer_num=2)

        structured_prompt_text = "\n".join(prompt for _, prompt in fake.structured_prompts)
        split_story_prompt = next(
            prompt for purpose, prompt in fake.structured_prompts if purpose == "split-story"
        )
        assert "@boss-simulator/docs/requirement_knowledges/doing/feature_a.md" in structured_prompt_text
        assert "@boss-simulator/docs/requirement_knowledges/neccesary/domain.md" in structured_prompt_text
        assert "# 本轮待拆需求文件" in split_story_prompt
        assert "# 背景知识库文件" in split_story_prompt
        assert "唯一 story 来源" in split_story_prompt
        assert "不得作为新增 story 来源" in split_story_prompt
        assert "用户希望能用邮箱+密码登录" not in structured_prompt_text
        assert "系统的最终使用者" not in structured_prompt_text
        assert "===== FILE:" not in structured_prompt_text

        from boss.db import Board
        b = Board()
        try:
            stories = b.list_stories()
            assert len(stories) == 2, stories
            assert stories[0].name == "邮箱密码登录"
            assert stories[0].depend_on_story_ids == []
            assert stories[0].expected_deliverables == "用户可以完成邮箱密码登录。"
            assert stories[1].name == "登录后的个人信息展示"
            assert stories[1].depend_on_story_ids == [stories[0].id]
            assert stories[1].expected_deliverables == "登录用户可以看到个人信息。"
            tasks = b.list_tasks()
            assert len(tasks) == 4, tasks
            assert tasks[0].depend_on_task_ids == []
            assert tasks[1].depend_on_task_ids == [tasks[0].id]
            assert "登录接口实现" in tasks[0].expected_deliverables
            print(f"[smoke] split OK: stories={len(stories)} tasks={len(tasks)}")
        finally:
            b.close()

        # 步骤2
        print("[smoke] run_work ...")
        orchestrator.run_work(agent_kind="claude", max_task_num=10, engineer_num=2)

        dev_prompt_text = "\n".join(prompt for _, prompt in fake.dev_prompts)
        assert "@../../../boss-simulator/docs/requirement_knowledges/doing/feature_a.md" in dev_prompt_text
        assert "@../../../boss-simulator/docs/requirement_knowledges/neccesary/domain.md" in dev_prompt_text
        assert "用户可以完成邮箱密码登录。" in dev_prompt_text
        assert "登录用户可以看到个人信息。" in dev_prompt_text
        assert "用户希望能用邮箱+密码登录" not in dev_prompt_text
        assert "系统的最终使用者" not in dev_prompt_text
        assert "===== FILE:" not in dev_prompt_text

        b = Board()
        try:
            stories = b.list_stories()
            tasks = b.list_tasks()
            for t in tasks:
                assert t.status == "done", t
                assert t.actual_deliverables, t
            assert all(s.status == "done" for s in stories), stories
            print(f"[smoke] work OK: 全部 {len(tasks)} 个 task 完成。")
        finally:
            b.close()

        from boss import git_ops

        b = Board()
        try:
            failed_task_id = b.insert_task(
                story_id=stories[0].id,
                name="失败残留清理",
                desc="模拟失败 task 留下的 worktree。",
                depend_on_task_ids=[],
                status="failed",
            )
        finally:
            b.close()
        failed_branch, failed_worktree = git_ops.make_branch_and_worktree(
            repo,
            "main",
            failed_task_id,
            "失败残留清理",
        )
        assert failed_worktree.exists()
        orchestrator.run_work(agent_kind="claude", max_task_num=1, engineer_num=1)
        assert not failed_worktree.exists(), failed_worktree
        branch_check = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{failed_branch}"],
            cwd=str(repo),
            check=False,
        )
        assert branch_check.returncode != 0, failed_branch

        # 校验 worktree 已清理
        leftover_wt = list((repo / ".boss" / "worktrees").glob("*"))
        assert leftover_wt == [], f"worktree 未清理: {leftover_wt}"
        # 校验合并到 main
        log_out = subprocess.run(
            ["git", "log", "--oneline", "-n", "20"],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        print("[smoke] git log:")
        print(log_out)
        assert "fake: dev-task-" in log_out, "未发现 fake agent 的提交"

        print("[smoke] 全部断言通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
