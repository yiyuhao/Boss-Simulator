"""Story / Task 数据结构。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class Story:
    id: int
    name: str
    type: str = "feature"
    depend_on_story_ids: List[int] = field(default_factory=list)
    desc: str = ""
    status: str = "pending"
    operator: Optional[str] = None
    created_time: str = ""
    updated_time: str = ""
    expected_deliverables: str = ""


@dataclass
class Task:
    id: int
    story_id: int
    name: str
    desc: str = ""
    depend_on_task_ids: List[int] = field(default_factory=list)
    status: str = "pending"
    operator: Optional[str] = None
    created_time: str = ""
    updated_time: str = ""
    expected_deliverables: str = ""
    actual_deliverables: str = ""
