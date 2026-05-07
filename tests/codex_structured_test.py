#!/usr/bin/env python3
"""Regression checks for Codex structured calls."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))

    from boss import config
    from boss.ai_agent import CodexAgent, _extract_json

    agent = CodexAgent("codex.cmd")
    prompt = "第一行指令\n第二行必须也传给 Codex"
    cwd = here

    split_cmd = agent._structured_cmd(prompt, cwd, "split-story")
    assert prompt not in split_cmd, split_cmd
    assert split_cmd[-1] == "-", split_cmd
    assert "--json" in split_cmd, split_cmd
    assert "--ephemeral" in split_cmd, split_cmd
    assert "shell_environment_policy.inherit=all" in split_cmd, split_cmd
    assert "--sandbox" in split_cmd and "read-only" in split_cmd, split_cmd
    assert split_cmd[split_cmd.index("-C") + 1] == str(cwd), split_cmd
    split_schema = Path(split_cmd[split_cmd.index("--output-schema") + 1])
    assert split_schema.name == "split_story.schema.json", split_schema
    assert split_schema.is_file(), split_schema

    task_cmd = agent._structured_cmd(prompt, cwd, "split-task-story-42")
    task_schema = Path(task_cmd[task_cmd.index("--output-schema") + 1])
    assert task_schema.name == "split_task.schema.json", task_schema
    assert task_schema.is_file(), task_schema

    dev_cmd = agent._dev_cmd(prompt, cwd)
    assert prompt not in dev_cmd, dev_cmd
    assert dev_cmd[-1] == "-", dev_cmd
    assert "--full-auto" in dev_cmd, dev_cmd
    assert "shell_environment_policy.inherit=all" in dev_cmd, dev_cmd
    assert dev_cmd[dev_cmd.index("-C") + 1] == str(cwd), dev_cmd
    assert agent._stdin_for_run(prompt) == prompt

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        worktree = tmp / "worktree"
        worktree.mkdir()
        common_git = tmp / "repo" / ".git"
        worktree_git = common_git / "worktrees" / "task-1"
        worktree_git.mkdir(parents=True)
        common_git.mkdir(parents=True, exist_ok=True)
        (worktree_git / "commondir").write_text("../..", encoding="utf-8")
        (worktree / ".git").write_text(f"gitdir: {worktree_git}\n", encoding="utf-8")
        handoff_dir = tmp / "control" / ".boss" / "handoff"
        handoff_dir.mkdir(parents=True)

        old_handoff_dir = config.HANDOFF_DIR
        config.HANDOFF_DIR = handoff_dir
        try:
            worktree_cmd = agent._dev_cmd(prompt, worktree)
            add_dirs = [
                Path(worktree_cmd[i + 1]).resolve()
                for i, value in enumerate(worktree_cmd)
                if value == "--add-dir"
            ]
            assert common_git.resolve() in add_dirs, worktree_cmd
            assert worktree_git.resolve() in add_dirs, worktree_cmd
            assert handoff_dir.resolve() in add_dirs, worktree_cmd
            assert (tmp / "repo").resolve() not in add_dirs, worktree_cmd
        finally:
            config.HANDOFF_DIR = old_handoff_dir

    env = agent._env_for_run(cwd, {})
    assert env["GIT_CONFIG_COUNT"] != "0", env
    safe_values = [
        value for key, value in env.items()
        if key.startswith("GIT_CONFIG_VALUE_")
    ]
    assert str(cwd).replace("\\", "/") in safe_values, safe_values

    jsonl = "\n".join(
        json.dumps(event, ensure_ascii=False)
        for event in [
            {"type": "thread.started", "thread_id": "test"},
            {
                "type": "item.completed",
                "item": {
                    "id": "item_0",
                    "type": "agent_message",
                    "text": "{\"new_stories\":[]}",
                },
            },
            {"type": "turn.completed"},
        ]
    )
    final_text = agent._extract_text_for_structured(jsonl)
    assert final_text == "{\"new_stories\":[]}", final_text
    assert _extract_json(final_text) == {"new_stories": []}

    fallback = "plain stdout"
    assert agent._extract_text_for_structured(fallback) == fallback

    print("[codex-structured] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
