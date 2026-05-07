"""SQLite 看板：连接管理 + schema migration + Story/Task CRUD。"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional

from . import config
from .models import Story, Task


_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS story (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT NOT NULL,
      type TEXT NOT NULL DEFAULT 'feature',
      depend_on_story_ids TEXT NOT NULL DEFAULT '[]',
      desc TEXT NOT NULL DEFAULT '',
      expected_deliverables TEXT NOT NULL DEFAULT '',
      status TEXT NOT NULL DEFAULT 'pending',
      operator TEXT,
      created_time TEXT NOT NULL,
      updated_time TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      story_id INTEGER NOT NULL REFERENCES story(id),
      name TEXT NOT NULL,
      desc TEXT NOT NULL DEFAULT '',
      depend_on_task_ids TEXT NOT NULL DEFAULT '[]',
      expected_deliverables TEXT NOT NULL DEFAULT '',
      actual_deliverables TEXT NOT NULL DEFAULT '',
      status TEXT NOT NULL DEFAULT 'pending',
      operator TEXT,
      created_time TEXT NOT NULL,
      updated_time TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_story ON task(story_id)",
    "CREATE INDEX IF NOT EXISTS idx_task_status ON task(status)",
    "CREATE INDEX IF NOT EXISTS idx_story_status ON story(status)",
]


_write_lock = threading.RLock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_to_story(row: sqlite3.Row) -> Story:
    return Story(
        id=row["id"],
        name=row["name"],
        type=row["type"],
        depend_on_story_ids=json.loads(row["depend_on_story_ids"] or "[]"),
        desc=row["desc"] or "",
        status=row["status"],
        operator=row["operator"],
        created_time=row["created_time"],
        updated_time=row["updated_time"],
        expected_deliverables=row["expected_deliverables"] or "",
    )


def _row_to_task(row: sqlite3.Row) -> Task:
    return Task(
        id=row["id"],
        story_id=row["story_id"],
        name=row["name"],
        desc=row["desc"] or "",
        depend_on_task_ids=json.loads(row["depend_on_task_ids"] or "[]"),
        expected_deliverables=row["expected_deliverables"] or "",
        actual_deliverables=row["actual_deliverables"] or "",
        status=row["status"],
        operator=row["operator"],
        created_time=row["created_time"],
        updated_time=row["updated_time"],
    )


class Board:
    """对 SQLite 看板的薄封装。

    - 多线程安全：所有写操作走 _write_lock；连接使用 check_same_thread=False。
    - 进程级别的并发不在这里保证（脚本通常一次只跑一个）。
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path else config.DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,  # autocommit; 我们用显式事务
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def close(self) -> None:
        self._conn.close()

    def _migrate(self) -> None:
        with _write_lock:
            cur = self._conn.cursor()
            for stmt in _SCHEMA:
                cur.execute(stmt)
            self._ensure_column(cur, "story", "expected_deliverables", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(cur, "task", "expected_deliverables", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(cur, "task", "actual_deliverables", "TEXT NOT NULL DEFAULT ''")

    def _ensure_column(
        self,
        cur: sqlite3.Cursor,
        table: str,
        column: str,
        definition: str,
    ) -> None:
        existing = {
            row["name"]
            for row in cur.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in existing:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    @contextmanager
    def _tx(self):
        with _write_lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                yield cur
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise

    # ----------------------- Story -----------------------

    def list_stories(self) -> List[Story]:
        cur = self._conn.execute("SELECT * FROM story ORDER BY id ASC")
        return [_row_to_story(r) for r in cur.fetchall()]

    def get_story(self, story_id: int) -> Optional[Story]:
        cur = self._conn.execute("SELECT * FROM story WHERE id=?", (story_id,))
        row = cur.fetchone()
        return _row_to_story(row) if row else None

    def list_existing_story_names(self) -> List[str]:
        cur = self._conn.execute(
            "SELECT name FROM story WHERE status<>?",
            (config.StoryStatus.DELETED.value,),
        )
        return [r["name"] for r in cur.fetchall()]

    def insert_story(
        self,
        name: str,
        type_: str,
        depend_on_story_ids: Iterable[int],
        desc: str,
        expected_deliverables: str = "",
    ) -> int:
        ts = _now()
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO story (
                  name,type,depend_on_story_ids,desc,expected_deliverables,status,created_time,updated_time
                )
                VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    name,
                    type_,
                    json.dumps(list(depend_on_story_ids)),
                    desc,
                    expected_deliverables,
                    config.StoryStatus.PENDING.value,
                    ts,
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def update_story_status(
        self,
        story_id: int,
        status: str,
        operator: Optional[str] = None,
    ) -> None:
        ts = _now()
        with self._tx() as cur:
            if operator is None:
                cur.execute(
                    "UPDATE story SET status=?, updated_time=? WHERE id=?",
                    (status, ts, story_id),
                )
            else:
                cur.execute(
                    "UPDATE story SET status=?, operator=?, updated_time=? WHERE id=?",
                    (status, operator, ts, story_id),
                )

    def update_story_fields(
        self,
        story_id: int,
        *,
        name: str,
        desc: str,
        expected_deliverables: str,
        status: str,
    ) -> Optional[Story]:
        ts = _now()
        with self._tx() as cur:
            cur.execute(
                """
                UPDATE story
                SET name=?, desc=?, expected_deliverables=?, status=?, updated_time=?
                WHERE id=?
                """,
                (name, desc, expected_deliverables, status, ts, story_id),
            )
            if cur.rowcount <= 0:
                return None
        return self.get_story(story_id)

    def reset_progress(self) -> None:
        """清空 story/task 进度数据，不影响运行日志和 worktree。"""
        with self._tx() as cur:
            cur.execute("DELETE FROM task")
            cur.execute("DELETE FROM story")
            cur.execute("DELETE FROM sqlite_sequence WHERE name IN (?,?)", ("task", "story"))

    # ----------------------- Task -----------------------

    def list_tasks(self, story_id: Optional[int] = None) -> List[Task]:
        if story_id is None:
            cur = self._conn.execute("SELECT * FROM task ORDER BY id ASC")
        else:
            cur = self._conn.execute(
                "SELECT * FROM task WHERE story_id=? ORDER BY id ASC", (story_id,)
            )
        return [_row_to_task(r) for r in cur.fetchall()]

    def get_task(self, task_id: int) -> Optional[Task]:
        cur = self._conn.execute("SELECT * FROM task WHERE id=?", (task_id,))
        row = cur.fetchone()
        return _row_to_task(row) if row else None

    def insert_task(
        self,
        story_id: int,
        name: str,
        desc: str,
        depend_on_task_ids: Iterable[int],
        status: str = "pending",
        expected_deliverables: str = "",
    ) -> int:
        ts = _now()
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO task (
                  story_id,name,desc,depend_on_task_ids,expected_deliverables,status,created_time,updated_time
                )
                VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    story_id,
                    name,
                    desc,
                    json.dumps(list(depend_on_task_ids)),
                    expected_deliverables,
                    status,
                    ts,
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def update_task_deliverables(self, task_id: int, actual: str) -> None:
        ts = _now()
        with self._tx() as cur:
            cur.execute(
                "UPDATE task SET actual_deliverables=?, updated_time=? WHERE id=?",
                (actual, ts, task_id),
            )

    def update_task_status(
        self,
        task_id: int,
        status: str,
        operator: Optional[str] = None,
    ) -> None:
        ts = _now()
        with self._tx() as cur:
            if operator is None:
                cur.execute(
                    "UPDATE task SET status=?, updated_time=? WHERE id=?",
                    (status, ts, task_id),
                )
            else:
                cur.execute(
                    "UPDATE task SET status=?, operator=?, updated_time=? WHERE id=?",
                    (status, operator, ts, task_id),
                )

    def update_task_fields(
        self,
        task_id: int,
        *,
        name: str,
        desc: str,
        expected_deliverables: str,
        status: str,
    ) -> Optional[Task]:
        ts = _now()
        with self._tx() as cur:
            cur.execute(
                """
                UPDATE task
                SET name=?, desc=?, expected_deliverables=?, status=?, updated_time=?
                WHERE id=?
                """,
                (name, desc, expected_deliverables, status, ts, task_id),
            )
            if cur.rowcount <= 0:
                return None
        return self.get_task(task_id)

    def reset_failed_tasks_for_retry(self) -> int:
        """Reset failed tasks to pending for an explicit retry request."""
        ts = _now()
        with self._tx() as cur:
            cur.execute(
                """
                UPDATE task SET status=?, operator=NULL, updated_time=?
                WHERE status=?
                """,
                (
                    config.TaskStatus.PENDING.value,
                    ts,
                    config.TaskStatus.FAILED.value,
                ),
            )
            return cur.rowcount

    def claim_task(self, task_id: int, operator: str) -> bool:
        """原子地把一个 pending task 抢占为 running。成功返回 True。"""
        ts = _now()
        with self._tx() as cur:
            cur.execute(
                """
                UPDATE task SET status=?, operator=?, updated_time=?
                WHERE id=? AND status=?
                """,
                (
                    config.TaskStatus.RUNNING.value,
                    operator,
                    ts,
                    task_id,
                    config.TaskStatus.PENDING.value,
                ),
            )
            return cur.rowcount > 0
