#!/usr/bin/env python3
"""Prompt regression checks for implementation-vs-spec guardrails."""

from __future__ import annotations

import sys
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))

    from boss import prompts
    from boss.models import Story, Task

    sample_story = Story(
        id=1,
        name="肩撞特效",
        desc="实现肩撞技能的视觉效果。",
        expected_deliverables="肩撞技能在战斗中可见并满足验收。",
    )
    sample_other_story = Story(
        id=2,
        name="肩撞音效",
        desc="实现肩撞技能的音效。",
        status="pending",
        expected_deliverables="肩撞触发时播放对应音效。",
    )
    story_prompt = prompts.build_split_story_prompt(
        "@docs/requirement_knowledges/doing/feature_a.md",
        "@docs/requirement_knowledges/neccesary/domain.md",
        [sample_story],
    )
    sample_task = Task(
        id=1,
        story_id=1,
        name="实现肩撞特效",
        desc="添加实际 VFX 行为。",
        expected_deliverables="## 改动文件\n\nVFX.cs",
    )
    sample_sibling_task = Task(
        id=2,
        story_id=1,
        name="实现肩撞特效收尾",
        desc="特效尾迹与衰减处理。",
        status="pending",
    )
    doing_refs = "@docs/requirement_knowledges/doing/feature_a.md"
    task_prompt = prompts.build_split_task_prompt(
        "必要知识库",
        sample_story,
        [sample_story, sample_other_story],
        doing_refs,
    )
    dev_prompt = prompts.build_dev_prompt(
        "必要知识库",
        sample_story,
        sample_task,
        [sample_story, sample_other_story],
        [sample_task, sample_sibling_task],
        doing_refs,
        "必须使用项目指定工具；不得自行改用未允许的替代方案。",
        upstream_deliverables_text="### 来自 task #0 (基础能力)\n\n复用 BaseVfx",
        handoff_path="/tmp/boss-simulator/.boss/handoff/task-1.md",
    )

    story_needles = [
        "本轮待拆需求文件",
        "唯一 story 来源",
        "背景知识库文件",
        "不得作为新增 story 来源",
        "不得从背景知识库文件独立新增 story",
        "depend_on_story_indexes",
        "expected_deliverables",
        "需求/验收层面",
        "路径必须相对当前目标仓库根目录",
        "禁止以 boss-simulator/",
        "@boss-simulator 只表示只读知识库引用",
        "肩撞技能在战斗中可见并满足验收。",
    ]
    task_needles = [
        "除非 story 明确要求文档交付",
        "不要拆出\"编写 spec / 技术方案 / 知识库文档\"类 task",
        "不能用新增文档代替实现",
        "不要读取或递归遍历 .boss",
        "最终目标（所有 story 共同要交付的需求",
        "所有 story 概览",
        "全局视野是只读上下文",
        "避免注意力漂移",
        "expected_deliverables",
        "改动文件",
        "对外接口",
        "关键约定",
        "给依赖方的使用提示",
        "路径必须相对当前目标仓库根目录",
        "HTML PPT 应写为 docs/tech-share-ppt/",
        "禁止以 boss-simulator/",
        "肩撞技能在战斗中可见并满足验收。",
        "肩撞触发时播放对应音效。",
        "@docs/requirement_knowledges/doing/feature_a.md",
        "\"name\": \"肩撞音效\"",
    ]
    dev_needles = [
        "docs/requirement_knowledges 与 docs/tech_knowledges 是输入知识库",
        "不得通过新增 *_Spec.md",
        "如果当前 task 不是文档任务",
        "必须继续完成代码、资源、配置或测试等实际行为变更后再提交",
        "唯一可写目标项目",
        "不得切换到兄弟目录、原始主仓库或其他项目目录实现",
        "projectRoot 与当前 cwd 不一致，也允许使用工具",
        "最终文件改动、测试和提交必须落在当前 cwd/worktree",
        "commit message 必须用当前 task.name 作为标题",
        "当前 task.desc 作为正文",
        "commit message 使用 task.name + task.desc",
        "项目强制执行规则",
        "项目规则要求使用特定工具、流程、命令",
        "禁止某类替代方案",
        "若工具环境与当前 cwd 不完全一致",
        "最终提交来自当前 cwd",
        "必须使用项目指定工具",
        "最终目标（所有 story 共同要交付的需求",
        "所有 story 概览",
        "当前 story 下的所有 task",
        "全局视野是只读上下文",
        "避免注意力漂移",
        "上游依赖任务的交付清单",
        "### 来自 task #0 (基础能力)",
        "你的预期交付清单",
        "## 改动文件",
        "完工后必须把实际交付清单写入此文件",
        "/tmp/boss-simulator/.boss/handoff/task-1.md",
        "唯一允许写入的非 cwd 路径",
        "上游交付清单是真相来源",
        "禁止写入 ./boss-simulator",
        "不是交付目录",
        "必须去掉该前缀",
        "docs/tech-share-ppt/index.html",
        "肩撞技能在战斗中可见并满足验收。",
        "肩撞触发时播放对应音效。",
        "@docs/requirement_knowledges/doing/feature_a.md",
        "\"name\": \"肩撞音效\"",
        "\"name\": \"实现肩撞特效收尾\"",
    ]

    missing = [needle for needle in story_needles if needle not in story_prompt]
    missing.extend(needle for needle in task_needles if needle not in task_prompt)
    missing.extend(needle for needle in dev_needles if needle not in dev_prompt)
    if missing:
        raise AssertionError(f"prompt guardrails missing: {missing}")
    if "depend_on_story_ids" in story_prompt:
        raise AssertionError("split story prompt should use depend_on_story_indexes, not ids")

    generic_prompt_text = prompts.DEV_TASK_SYSTEM + prompts.DEV_TASK_USER_TEMPLATE
    project_specific_needles = ["Unity", "MCP", "batchmode", "Unity.exe"]
    leaked = [
        needle for needle in project_specific_needles
        if needle in generic_prompt_text
    ]
    if leaked:
        raise AssertionError(f"generic prompt leaked project-specific rules: {leaked}")

    print("[prompt-guard] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
