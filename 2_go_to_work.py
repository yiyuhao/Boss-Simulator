#!/usr/bin/env python3
"""步骤2：在 git worktree 中并行驱动多个 AI agent 完成 task，自动合回当前分支。

用法：
    python3 2_go_to_work.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from boss import config  # noqa: E402
from boss.orchestrator import run_work  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="并行驱动 AI agent 在 git worktree 中开发 task，并合回当前分支。",
    )
    parser.add_argument(
        "--max-task-num",
        "-m",
        type=int,
        default=100,
        help="本次最多完成的任务数，达到后退出（默认 100）。",
    )
    parser.add_argument(
        "--engineer-num",
        "-n",
        type=int,
        default=1,
        help="同时并发的工程师 AI agent 最大数量（默认 1）。",
    )
    parser.add_argument(
        "--agent",
        "-a",
        choices=[config.AgentKind.CLAUDE.value, config.AgentKind.CODEX.value],
        default=config.AgentKind.CODEX.value,
        help="使用哪种 AI agent（默认 codex）",
    )
    parser.add_argument(
        "--target-root",
        type=Path,
        default=None,
        help="被开发的目标项目仓库根目录；默认使用 boss-simulator 的父级 Git 仓库。",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="先将 failed task 重置为 pending，再尝试继续开发（默认不重试失败任务）。",
    )
    args = parser.parse_args()

    if args.max_task_num <= 0 or args.engineer_num <= 0:
        print("--max-task-num 与 --engineer-num 必须 >= 1", file=sys.stderr)
        return 2

    return run_work(
        agent_kind=args.agent,
        max_task_num=args.max_task_num,
        engineer_num=args.engineer_num,
        target_root=args.target_root,
        retry_failed=args.retry_failed,
    )


if __name__ == "__main__":
    raise SystemExit(main())
