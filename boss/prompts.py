"""prompt 模板：拆 story / 拆 task / 开发任务。

所有模板都要求 AI 仅输出 JSON（不要解释、不要 markdown 格式），
配合 ai_agent.py 中的 JSON 提取逻辑。
"""

from __future__ import annotations

import json
from typing import Iterable, List

from .models import Story, Task


# ============================================================
# 1. 拆 story
# ============================================================

SPLIT_STORY_SYSTEM = """你是一名资深敏捷工程师，负责把已确认的需求文档拆解成 story。
严格遵循以下规则：
1. 只输出 JSON，不要任何解释、不要 markdown 格式。
2. 你需要了解的文件我会以 @path 引用形式提供，你必须读取这些文件内容，不要只根据文件名推断。
3. "本轮待拆需求文件"是唯一 story 来源；"背景知识库文件"只用于理解术语、规则、验收细节和上下文。
4. 不得从背景知识库文件独立新增 story；只有本轮待拆需求明确点名或明确引用的范围才可以展开。
5. 如果本轮待拆需求只写某个对象的重做、修复或新增，只能围绕该对象新增 story，不要扩展到背景文档里的其他对象。
6. story 名称和描述只与"需求"有关，避免出现技术性描述。
7. 粒度遵循敏捷最佳实践（一般 1~3 天可完成）。
8. 如果某条需求是 bug 修复，type 设为 "bug"，否则为 "feature"。
9. 只能"增量新增"：与下方"已存在 story"重复或语义相同的不要再产出。
10. 如果当前需求已经被全部拆完，直接返回 {"new_stories": []}。
11. 数组顺序即创建顺序。new_stories 之间的依赖通过 depend_on_story_indexes（本次返回数组中的下标，从 0 开始）表达；不允许引用已存在 story（已存在 story 仅用于去重判断）。
12. 确保story按照步骤实现就能完整无遗漏覆盖需求文档中的所有需求，如果不能，则重新拆分story。
13. 为每个 story 给出 expected_deliverables，描述该 story 完成后对用户、业务或验收方可确认的交付产物；保持需求/验收层面，不要写具体代码实现方案。
14. expected_deliverables 中的文件路径必须相对当前目标仓库根目录；禁止以 ./boss-simulator作为交付路径前缀。@boss-simulator 只表示只读知识库引用，不是交付目录。
"""


SPLIT_STORY_USER_TEMPLATE = """# 本轮待拆需求文件（唯一 story 来源）

{doing_knowledge}

# 背景知识库文件（只作知识参考，不得作为新增 story 来源）

{background_knowledge}

# 已存在 story（仅供查重，请避免重复）

{existing_stories_json}

# 你的任务

请基于"本轮待拆需求文件"，思考推理出如何一步步实现这个需求。然后对照"已存在 story"，输出本次需要"新增"的 story 列表。
仅输出符合下方 schema 的 JSON：

{{
  "new_stories": [
    {{
      "name": "string",
      "type": "feature | bug",
      "depend_on_story_indexes": [int, ...],
      "desc": "string",
      "expected_deliverables": "string"
    }}
  ]
}}

字段补充说明：
- depend_on_story_indexes：依赖的 story 的索引，从 0 开始
- expected_deliverables： story预期交付产物列表，填写新增或修改的文件路径，比如："新增：src/api/xxx"、"修改：docs/xxx"
"""


def render_existing_stories(stories: Iterable[Story]) -> str:
    return json.dumps(
        [
            {
                "id": s.id,
                "name": s.name,
                "type": s.type,
                "desc": s.desc,
                "status": s.status,
                "expected_deliverables": s.expected_deliverables,
            }
            for s in stories
        ],
        ensure_ascii=False,
        indent=2,
    )


def build_split_story_prompt(
    doing_knowledge: str,
    background_knowledge: str,
    existing_stories: List[Story],
) -> str:
    return (
        SPLIT_STORY_SYSTEM
        + "\n\n"
        + SPLIT_STORY_USER_TEMPLATE.format(
            doing_knowledge=doing_knowledge,
            background_knowledge=background_knowledge,
            existing_stories_json=render_existing_stories(existing_stories),
        )
    )


# ============================================================
# 2. 拆 task
# ============================================================

SPLIT_TASK_SYSTEM = """你是一名资深敏捷工程师，负责把单个 story 拆解成 task。
严格遵循以下规则：
1. 只输出 JSON，不要任何解释、不要 markdown 格式。
2. 必要知识库以 @path 文件引用形式提供，你必须读取这些文件内容，不要只根据文件名推断。
3. task 粒度：人工 0.5~8 小时可完成。太小则合并、太大则继续拆。
4. 每个 story 至少返回 1 个 task。
5. 数组顺序即依赖创建顺序。task 之间的依赖通过 depend_on_task_indexes（本次返回数组中的下标，从 0 开始）表达。
6. task name 言简意赅，desc 写细节。
7. 检查"代码现状"，如果 story 已经全部实现，把 is_story_done 设为 true 且 tasks 数组依然要给出该 story 的完整 task 拆分（每条标注为已完成下标），便于后续追溯。
8. 若部分 task 已完成，把它们的下标写入 completed_task_indexes。
9. 除非 story 明确要求文档交付，否则不要拆出"编写 spec / 技术方案 / 知识库文档"类 task。
10. 实现型 task 必须指向代码、资源、配置、测试或可运行行为变更，不能用新增文档代替实现。
11. 检查代码现状时不要读取或递归遍历 .boss、.git、__pycache__、Library、Temp、obj、bin、node_modules 等运行时/缓存/依赖目录。
12. 全局视野是只读上下文：必须先反复对照"最终目标"理解整体交付范围，再参考"所有 story 概览"理解当前 story 在全局中的位置；不允许跨 story 拆 task，也不要修改或重复其他 story 的范围。每一个 task 都必须能追溯回最终目标，避免注意力漂移。
13. 确保拆出来的task按照步骤实现就能完整无遗漏覆盖当前story的所有要求，如果不能，则重新拆分task。
14. 为每个 task 给出 expected_deliverables，描述该 story 完成后对用户、业务或验收方可确认的交付产物；保持需求/验收层面，不要写具体代码实现方案。
15. expected_deliverables 中的文件路径必须相对当前目标仓库根目录；禁止以 ./boss-simulator作为交付路径前缀。@boss-simulator 只表示只读知识库引用，不是交付目录。
"""


SPLIT_TASK_USER_TEMPLATE = """# 最终目标（所有 story 共同要交付的需求，必须反复对照，避免注意力漂移）

{doing_knowledge}

# 所有 story 概览（仅供全局视野，不要替换或修改其他 story 的 task）

{all_stories_json}

# 必要知识库文件

{knowledge}

# 当前 story

{story_json}

# 你的任务

请基于上述信息，思考推理出一步步实现这个story的步骤流程是什么。然后把当前 story 拆解为 task 列表。
仅输出如下 JSON：

{{
  "is_story_done": false,
  "completed_task_indexes": [int, ...],
  "tasks": [
    {{
      "name": "string",
      "desc": "string",
      "depend_on_task_indexes": [int, ...],
      "expected_deliverables": "string"
    }}
  ]
}}

字段补充说明：
- depend_on_task_indexes：依赖的 task的索引，从 0 开始
- expected_deliverables： task预期交付产物列表，填写新增或修改的文件路径，比如："新增：src/api/xxx, 修改：docs/xxx"；必要时补充改动文件、对外接口、关键约定、给依赖方的使用提示
"""


def render_story(story: Story) -> str:
    return json.dumps(
        {
            "id": story.id,
            "name": story.name,
            "type": story.type,
            "desc": story.desc,
            "depend_on_story_ids": story.depend_on_story_ids,
            "expected_deliverables": story.expected_deliverables,
        },
        ensure_ascii=False,
        indent=2,
    )


def render_all_stories(stories: Iterable[Story]) -> str:
    return json.dumps(
        [
            {
                "id": s.id,
                "name": s.name,
                "type": s.type,
                "desc": s.desc,
                "status": s.status,
                "expected_deliverables": s.expected_deliverables,
            }
            for s in stories
        ],
        ensure_ascii=False,
        indent=2,
    )


def render_sibling_tasks(tasks: Iterable[Task]) -> str:
    return json.dumps(
        [
            {
                "id": t.id,
                "name": t.name,
                "desc": t.desc,
                "status": t.status,
            }
            for t in tasks
        ],
        ensure_ascii=False,
        indent=2,
    )


def build_split_task_prompt(
    knowledge: str,
    story: Story,
    all_stories: List[Story],
    doing_knowledge: str,
) -> str:
    return (
        SPLIT_TASK_SYSTEM
        + "\n\n"
        + SPLIT_TASK_USER_TEMPLATE.format(
            doing_knowledge=doing_knowledge,
            all_stories_json=render_all_stories(all_stories),
            knowledge=knowledge,
            story_json=render_story(story),
        )
    )


# ============================================================
# 3. 开发任务
# ============================================================

DEV_TASK_SYSTEM = """你是一名资深工程师，负责实现下方 task。严格遵循：

1. 必要前置：完整阅读"必要知识库"、当前 story、当前 task；必要知识库以 @path 文件引用形式提供，你必须读取这些文件内容。
2. 工作流：
   - 第一步：制定开发 plan（思考实现步骤、影响面、测试方案）。
   - 第二步：按 plan 直接实现，所有决策默认采用业内最佳实践。
   - 第三步：跑通项目自动化测试用例（必须）。
   - 第四步：使用 git 提交；commit message 必须用当前 task.name 作为标题，当前 task.desc 作为正文（desc 为空则只用 name）。
3. 工作目录就是当前 cwd（一个独立 git worktree），它是唯一可写目标项目；允许自由修改 cwd 内文件并 git commit。不得切换到兄弟目录、原始主仓库或其他项目目录实现；如果 cwd 不是目标项目，必须直接失败并说明原因。使用工具时如果显示 projectRoot 与当前 cwd 不一致，也允许使用工具；但最终文件改动、测试和提交必须落在当前 cwd/worktree，并在必要时把工具生成或验证得到的结果同步回当前 cwd。
4. 你不需要 push、不需要合并，其他角色会负责合并到主分支。
5. 实现完毕后简短说明你做了什么、跑了哪些测试。
6. docs/requirement_knowledges 与 docs/tech_knowledges 是输入知识库，默认只作为背景阅读，不要把新增技术规格文档当成实现结果。
7. 除非当前 story/task 明确要求交付文档，否则不得通过新增 *_Spec.md、技术规范、设计文档、README 或知识库文档来代替代码实现。
8. 提交前自检：如果当前 task 不是文档任务，而 git diff 只有 docs/、*.md、*Spec* 或文档类文件变更，说明尚未完成实现；必须继续完成代码、资源、配置或测试等实际行为变更后再提交。
9. 项目规则：下方"项目强制执行规则"优先于一般建议；如果项目规则要求使用特定工具、流程、命令或禁止某类替代方案，必须遵守。若工具环境与当前 cwd 不完全一致，仍应在不修改错误项目的前提下继续推进任务，并确保最终提交来自当前 cwd。
10. 全局视野是只读上下文：必须先反复对照"最终目标"理解整体交付范围，再参考"所有 story 概览"和"当前 story 下的所有 task"理解当前 task 的位置和边界；不允许越权实现其他 story 或兄弟 task 的范围，也不要重复它们的工作。每一次决策都必须能追溯回最终目标，避免注意力漂移。
11. 上游交付清单是真相来源：文件路径、接口名、关键约定都要优先复用，不要重新发明。
12. 除当前 cwd 外，唯一允许写入的非 cwd 路径是下方提示的 handoff 文件绝对路径；只写实际交付清单，不得把该文件加入 git commit。
13. 交付路径必须位于当前 cwd/worktree 的仓库根目录下；禁止写入 ./boss-simulator目录中。@boss-simulator 只表示只读知识库引用，不是交付目录。
"""


DEV_TASK_USER_TEMPLATE = """# 项目强制执行规则（可能为空，为空就忽略）

{project_rules}

# 最终目标（所有 story 共同要交付的需求，必须反复对照，避免注意力漂移）

{doing_knowledge}

# 所有 story 概览（仅供全局视野，不要替换或修改其他 story 的 task）

{all_stories_json}

# 必要知识库文件

{knowledge}

# 当前 story

{story_json}

# 当前 story 下的所有 task（仅供你了解兄弟 task 的边界，不要替它们写代码）

{sibling_tasks_json}

# 上游依赖任务的交付清单（如果存在依赖任务，则必读，按这些已落地的产物协作）

{upstream_deliverables_text}

# 当前 task（你的任务）

{task_json}

# 你的预期交付清单（拆 task 时约定的边界参考）

{expected_deliverables}

路径要求：实际交付必须写入当前 cwd/worktree 的仓库根目录；不要写入 ./boss-simulator。

# 完工后必须把实际交付清单写入此文件（绝对路径；优先列出文件路径），如果不是文件，则简要写入实际交付内容

{handoff_path}

# 现在开始实现当前 task（你的任务）。
## 要求
- 严格参照我提供的“最终目标”、story信息和task信息，思考推理出如何实现这个task，然后再进行实现。实现时，不要擅自增加“最终目标”中没有提及的需求。
- 完成后请确保已 git commit，且 commit message 使用 task.name + task.desc。
"""


def render_task(task: Task) -> str:
    return json.dumps(
        {
            "id": task.id,
            "story_id": task.story_id,
            "name": task.name,
            "desc": task.desc,
            "depend_on_task_ids": task.depend_on_task_ids,
        },
        ensure_ascii=False,
        indent=2,
    )


def build_dev_prompt(
    knowledge: str,
    story: Story,
    task: Task,
    all_stories: List[Story],
    sibling_tasks: List[Task],
    doing_knowledge: str,
    project_rules: str = "(无项目强制执行规则)",
    upstream_deliverables_text: str = "(无上游交付清单)",
    handoff_path: str = "(未提供 handoff 路径)",
) -> str:
    return (
        DEV_TASK_SYSTEM
        + "\n\n"
        + DEV_TASK_USER_TEMPLATE.format(
            project_rules=project_rules,
            doing_knowledge=doing_knowledge,
            all_stories_json=render_all_stories(all_stories),
            knowledge=knowledge,
            story_json=render_story(story),
            sibling_tasks_json=render_sibling_tasks(sibling_tasks),
            upstream_deliverables_text=upstream_deliverables_text,
            task_json=render_task(task),
            expected_deliverables=task.expected_deliverables or "(无预期交付清单)",
            handoff_path=handoff_path,
        )
    )


# ============================================================
# 4. 解决 git 冲突
# ============================================================

CONFLICT_RESOLVE_TEMPLATE = """当前 git worktree 在 rebase / merge 过程中产生了冲突，需要你解决。

# 当前 task 上下文

{task_json}

# 冲突信息（git 状态）

{git_status}

要求：
1. 阅读所有冲突文件（含 <<<<<<<、=======、>>>>>>> 标记），按"保留双方有效改动"的原则解决。
2. 解决后必须 `git add <file>` 并 `git rebase --continue`（或对 merge 场景进行 `git commit`）。如需创建新的 commit，commit message 必须用当前 task.name 作为标题，当前 task.desc 作为正文（desc 为空则只用 name）。
3. 最后再次跑通测试用例。
4. 不要 push，不要 force。
"""


def build_conflict_prompt(task: Task, git_status: str) -> str:
    return CONFLICT_RESOLVE_TEMPLATE.format(
        task_json=render_task(task),
        git_status=git_status,
    )
