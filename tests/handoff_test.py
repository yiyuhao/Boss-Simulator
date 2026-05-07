#!/usr/bin/env python3
"""Regression checks for task deliverable handoff persistence and collection."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))

    from boss import config, orchestrator
    from boss.db import Board

    with tempfile.TemporaryDirectory() as td:
        board = Board(db_path=Path(td) / "board.sqlite")
        try:
            split_story_id = board.insert_story(
                name="拆分持久化",
                type_="feature",
                depend_on_story_ids=[],
                desc="保存预期交付清单。",
            )
            split_story = board.get_story(split_story_id)
            assert split_story is not None
            orchestrator._persist_tasks_for_story(
                board,
                split_story,
                {
                    "is_story_done": False,
                    "completed_task_indexes": [],
                    "tasks": [
                        {
                            "name": "保存 expected",
                            "desc": "写入 task.expected_deliverables。",
                            "depend_on_task_indexes": [],
                            "expected_deliverables": "## 改动文件\n\nboss/db.py",
                        }
                    ],
                },
            )
            persisted = board.list_tasks(story_id=split_story_id)[0]
            assert "boss/db.py" in persisted.expected_deliverables

            upstream_story_id = board.insert_story(
                name="上游 story",
                type_="feature",
                depend_on_story_ids=[],
                desc="提供跨 story 产物。",
            )
            expected_only = board.insert_task(
                story_id=upstream_story_id,
                name="仅有预期",
                desc="done 后回退 expected。",
                depend_on_task_ids=[],
                status=config.TaskStatus.DONE.value,
                expected_deliverables="expected only",
            )
            actual_wins = board.insert_task(
                story_id=upstream_story_id,
                name="实际覆盖预期",
                desc="actual 优先。",
                depend_on_task_ids=[],
                status=config.TaskStatus.DONE.value,
                expected_deliverables="old expected",
            )
            board.update_task_deliverables(actual_wins, "actual wins")
            board.insert_task(
                story_id=upstream_story_id,
                name="未完成不上游",
                desc="pending 不应注入。",
                depend_on_task_ids=[],
                status=config.TaskStatus.PENDING.value,
                expected_deliverables="pending body",
            )

            current_story_id = board.insert_story(
                name="当前 story",
                type_="feature",
                depend_on_story_ids=[upstream_story_id],
                desc="消费上游 story。",
            )
            direct_dep = board.insert_task(
                story_id=current_story_id,
                name="直接依赖",
                desc="同 story 直接依赖。",
                depend_on_task_ids=[],
                status=config.TaskStatus.DONE.value,
                expected_deliverables="direct expected",
            )
            current_task_id = board.insert_task(
                story_id=current_story_id,
                name="当前任务",
                desc="需要注入上游。",
                depend_on_task_ids=[direct_dep],
            )
            current_story = board.get_story(current_story_id)
            current_task = board.get_task(current_task_id)
            assert current_story is not None
            assert current_task is not None

            text = orchestrator._collect_upstream_deliverables(
                board,
                current_story,
                current_task,
            )
            assert "### 来自 task #" in text
            assert "直接依赖" in text
            assert "direct expected" in text
            assert "仅有预期" in text
            assert "expected only" in text
            assert "实际覆盖预期" in text
            assert "actual wins" in text
            assert "old expected" not in text
            assert "pending body" not in text
            assert str(expected_only) in text
        finally:
            board.close()

    print("[handoff] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
