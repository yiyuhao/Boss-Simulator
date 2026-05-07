#!/usr/bin/env python3
"""步骤1：基于 docs/** 自动拆 story 与 task，写入 .boss/board.sqlite。

用法：
    python3 1_generate_stories_and_tasks.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 允许直接以脚本方式执行（无需安装包）。不要 resolve()，否则 Windows
# junction 会被折叠到真实目录，导致父级目标仓库推导错误。
sys.path.insert(0, str(Path(__file__).parent))

from boss import config  # noqa: E402
from boss.orchestrator import run_split  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="拆 story 与 task：读取 docs/** 必要知识库，把需求增量写入 .boss/board.sqlite。",
    )
    parser.add_argument(
        "--engineer-num",
        "-n",
        type=int,
        default=1,
        help="拆 task 时并发的工程师 AI agent 数量（默认 1）",
    )
    parser.add_argument(
        "--agent",
        "-a",
        choices=[config.AgentKind.CLAUDE.value, config.AgentKind.CODEX.value],
        default=config.AgentKind.CODEX.value,
        help="使用哪种 AI agent（默认 codex）",
    )
    parser.add_argument(
        "--reset-board",
        action="store_true",
        help="先清空 .boss/board.sqlite 中的 story/task 数据，再重新拆分。",
    )
    parser.add_argument(
        "--target-root",
        type=Path,
        default=None,
        help="被开发的目标项目仓库根目录；默认使用 boss-simulator 的父级 Git 仓库。",
    )
    args = parser.parse_args()

    if args.engineer_num <= 0:
        print("--engineer-num 必须 >= 1", file=sys.stderr)
        return 2

    run_split(
        agent_kind=args.agent,
        engineer_num=args.engineer_num,
        reset_board=args.reset_board,
        target_root=args.target_root,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
