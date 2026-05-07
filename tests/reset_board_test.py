#!/usr/bin/env python3
"""Regression check for explicit board reset."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))

    from boss.db import Board

    with tempfile.TemporaryDirectory() as td:
        db_path = Path(td) / "board.sqlite"
        board = Board(db_path=db_path)
        try:
            story_id = board.insert_story(
                name="错误需求",
                type_="feature",
                depend_on_story_ids=[],
                desc="应被重置清理。",
                expected_deliverables="应被重置清理的产物。",
            )
            assert board.get_story(story_id).expected_deliverables == "应被重置清理的产物。"
            board.insert_task(
                story_id=story_id,
                name="错误任务",
                desc="应被重置清理。",
                depend_on_task_ids=[],
            )

            board.reset_progress()
            assert board.list_stories() == []
            assert board.list_tasks() == []

            next_story_id = board.insert_story(
                name="重新拆分",
                type_="feature",
                depend_on_story_ids=[],
                desc="重置后 id 应从 1 开始。",
            )
            assert next_story_id == 1, next_story_id
        finally:
            board.close()

        legacy_db = Path(td) / "legacy.sqlite"
        conn = sqlite3.connect(legacy_db)
        try:
            conn.executescript(
                """
                CREATE TABLE story (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  name TEXT NOT NULL,
                  type TEXT NOT NULL DEFAULT 'feature',
                  depend_on_story_ids TEXT NOT NULL DEFAULT '[]',
                  desc TEXT NOT NULL DEFAULT '',
                  status TEXT NOT NULL DEFAULT 'pending',
                  operator TEXT,
                  created_time TEXT NOT NULL,
                  updated_time TEXT NOT NULL
                );
                CREATE TABLE task (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  story_id INTEGER NOT NULL REFERENCES story(id),
                  name TEXT NOT NULL,
                  desc TEXT NOT NULL DEFAULT '',
                  depend_on_task_ids TEXT NOT NULL DEFAULT '[]',
                  status TEXT NOT NULL DEFAULT 'pending',
                  operator TEXT,
                  created_time TEXT NOT NULL,
                  updated_time TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                INSERT INTO story (name,type,depend_on_story_ids,desc,status,created_time,updated_time)
                VALUES ('旧 story','feature','[]','','pending','t','t')
                """
            )
            conn.execute(
                """
                INSERT INTO task (story_id,name,desc,depend_on_task_ids,status,created_time,updated_time)
                VALUES (1,'旧 task','','[]','pending','t','t')
                """
            )
            conn.commit()
        finally:
            conn.close()

        legacy_board = Board(db_path=legacy_db)
        try:
            story = legacy_board.get_story(1)
            assert story is not None
            assert story.expected_deliverables == ""
            task = legacy_board.get_task(1)
            assert task is not None
            assert task.expected_deliverables == ""
            assert task.actual_deliverables == ""
            legacy_board.update_task_deliverables(1, "实际交付")
            assert legacy_board.get_task(1).actual_deliverables == "实际交付"
        finally:
            legacy_board.close()

    print("[reset-board] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
