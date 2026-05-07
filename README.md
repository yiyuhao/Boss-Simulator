# Boss-Simulator

本地运行的 AI 开发任务编排器：基于已确认的需求文档与技术文档，自动拆分 story 与 task，并协调多个 Claude Code / Codex agent 在隔离的 git worktree 中并行开发，通过 SQLite 看板跟踪进度、失败和合并状态。

## 用真实的例子来说明本项目能做什么

### 1. 给出需求文档

> 制作一个网页版水果忍者游戏，尽量原版复刻
> 
> 图片使用codex调用image2制作
> 音频特效等等自己想办法

### 2. 运行本项目，点击拆解任务：

![](assets/20260507_135538__.png)

将一键拆分好全部任务 （挂机0.5小时）
![](assets/20260507_135207___7fd54e12-f8e1-444c-b94e-62f7fd10c21d.png)

### 3. 页面上点击开始开发

![](assets/20260507_135556__.png)

### 得到成品 （期间什么都不用做，挂机3.5小时）

[网页版水果忍者demo](https://boss-simulator-demo.netlify.app)


![](assets/20260507_135926__.png)

## 适用前提

- 你的需求文档与技术文档（如有）已经过评审、确认。
- `boss-simulator/` 放在要开发的项目仓库内；默认控制它的父级 Git 仓库（`2_go_to_work.py` 会基于父级仓库当前分支创建 worktree 并最终合回当前分支）。如果控制器目录不在目标仓库内，用 `--target-root` 或 `BOSS_TARGET_ROOT` 指定目标仓库。
- 已在 PATH 中安装并完成登录：
  - `claude`（Claude Code CLI）
  - `codex`（Codex CLI，可选，仅当使用 `--agent codex` 时需要）

## 使用

整个 `boss-simulator/` 目录可以作为一个工具直接复制到任何项目内使用。

### 项目依赖和安装

运行本项目只依赖 Python 标准库，不需要安装第三方 Python 包（`requirements.txt` 仅作占位说明）。

前置依赖：

- `Python >= 3.9`
- `Git`（用于 `worktree`、分支创建与合并）
- 至少一种 AI CLI，并已登录可用：
  - `claude`（使用 `--agent claude` 时需要）
  - `codex`（使用 `--agent codex` 时需要，默认）

可用下面命令快速检查环境：

```bash
python3 --version
git --version
claude --version   # 若使用 claude
codex --version    # 若使用 codex
```

安装完成后可先执行：

```bash
python3 start.py
```

能成功启动页面即说明依赖已满足。

### 提供开发前AI需要了解的文档

将需求文档放入 `docs/requirement_knowledges/`：

- `neccesary/`：长期都需要被 AI 阅读的核心需求（如领域名词、约束、必要规则）
- `doing/`：本轮迭代要实现的需求 / 要修的 bug，**必须非空**

将技术文档（可选）放入 `docs/tech_knowledges/neccesary/`。

### 运行方式一 页面执行

#### 使用看板在页面运行执行

启动本地 Web 工作台：

```bash
python3 start.py
```

然后打开脚本输出的地址（默认优先 `http://127.0.0.1:8754`；如果默认端口不可用，会自动改用空闲端口并打印实际地址）。

页面包含两个标签：

- `看板`：支持搜索、状态筛选、分页和展开查看 task；看板数据只读取 `.boss/board.sqlite`，不提供手动编辑入口。
- `执行脚本`：在页面里执行两个主要流程，并在运行记录中查看命令、参数、退出码和 stdout/stderr 日志；运行中可强制停止当前脚本及其子进程。同一时间只允许一个页面脚本运行，避免多个 agent/worktree 流程互相抢资源。

`执行脚本` 标签中的入口：

- `步骤1：拆 Story / Task`：对应 `1_generate_stories_and_tasks.py`，参数包含 `--engineer-num`、`--agent`、`--reset-board`，页面会展示每个参数的备注。
- `步骤2：并行开发`：对应 `2_go_to_work.py`，参数包含 `--max-task-num`、`--engineer-num`、`--agent`，页面会展示每个参数的备注。

页面启动的脚本日志会写入 `.boss/runs/web-actions/`。
如果用 `python3 start.py --target-root <项目仓库>` 启动看板，页面里触发的步骤1/步骤2会通过环境变量继承同一个目标仓库。

也可以直接用任意 sqlite 客户端打开 `.boss/board.sqlite`：

```bash
sqlite3 .boss/board.sqlite "select id,name,status from story; select id,story_id,name,status from task;"
```

### 运行方式二 命令行执行

#### 1. 拆 story 与 task

```bash
python3 1_generate_stories_and_tasks.py --engineer-num 3 --agent claude
```

参数：

- `--engineer-num N`（拆 task 时的并发工程师数量，默认 1）
- `--agent {claude|codex}`（默认 `codex`）
- `--reset-board`（先清空 `.boss/board.sqlite` 中的 story/task 数据，再重新拆分）
- `--target-root PATH`（可选；被开发的目标项目仓库根目录，默认使用 `boss-simulator/` 的父级 Git 仓库）

执行后 `.boss/board.sqlite` 会增量补齐 story 与 task。已经拆完的 story 不会被改动；新增需求时再次执行该脚本即可。

#### 2. 并行开发

```bash
python3 2_go_to_work.py --max-task-num 10 --engineer-num 3 --agent claude
```

参数：

- `--max-task-num N`（本次最多完成的任务数，达到后退出）
- `--engineer-num M`（同时并发的工程师 agent 数）
- `--agent {claude|codex}`（默认 `codex`）
- `--target-root PATH`（可选；被开发的目标项目仓库根目录，默认使用 `boss-simulator/` 的父级 Git 仓库）

每个 worker 流程：

1. 从目标仓库当前分支拉一条 `boss/<task_id>-...` 分支并 `git worktree add` 到目标仓库 `.boss/worktrees/`
2. 在目标仓库 worktree 中调用 agent，传入必要知识库 `@path` 引用 + story + task，先 plan 再实现
3. 开发任务自身提交的 commit message 使用 task name 作为标题、task desc 作为正文；如果 agent 未提交，脚本会按同一规则兜底提交
4. 全局合并锁内 `git pull --rebase` + 合回当前分支
5. 清理 worktree 和分支
6. 在 SQLite 看板上更新 task / story 状态

任何步骤异常 → task 标记 `failed`，并自动清理本工具创建的 worktree/分支残留；排查信息保留在 `.boss/logs/` 和 `.boss/runs/`。

## 排错

- AI 长时间没有最终结果：控制台会每隔 15 秒打印一次 heartbeat，包含子进程 pid、已运行时间、距离上次输出的 idle 时间、stdout/stderr 字节数和 live log 路径；可用环境变量 `BOSS_AGENT_HEARTBEAT_SEC` 调整间隔，设为 `0` 可关闭。
- 页面启动的脚本明显异常：在 `执行脚本` 的运行记录中点击 `强制停止`，会终止该脚本 pid 及整棵子进程树；如果停止的是步骤2，已抢占且归属当前脚本 pid 的 running task 会标记为 `failed`，后续可用 `--retry-failed` 重试并走现有残留清理流程。
- AI 子进程卡死：默认 `BOSS_AGENT_IDLE_TIMEOUT_SEC=600`，子进程连续 600 秒没有任何 stdout/stderr 输出就会被视为卡死，整棵进程树（含 `cmd.exe`、`node`、`codex.exe`、`PowerShell`、`Unity.exe` 等）会被 `taskkill /T /F` 强杀，task 标 `failed`，worker 继续下一个任务；调高用 `BOSS_AGENT_IDLE_TIMEOUT_SEC=1800`，关闭设为 `0`。
- 想确认是否仍在运行：Windows PowerShell 可执行 `Get-Process | ? { $_.ProcessName -match 'python|codex|node|claude' }`；如果对应 pid 仍存在且 CPU/日志字节数在变化，通常仍在工作。
- 想实时看 AI 输出：执行 `Get-Content -Wait .boss/logs/<日志文件名>.log`。日志会在 agent 启动后立即创建，运行中追加 live output，结束后追加完整 stdout、stderr 和 return_code。
- AI 返回非预期：查看 `.boss/logs/<时间>-<agent>-<purpose>.log`，里面有完整 prompt、stdout、stderr；知识库文件在 prompt 中以 `@path` 引用呈现，不包含文档全文。
- worktree 残留：`git worktree list` 后 `git worktree remove --force <path>` 手动清理。
- 重置 story/task 进度：执行 `python3 1_generate_stories_and_tasks.py --reset-board` 重新拆分；需要彻底清掉运行日志和残留状态时再删除整个 `.boss/`。

## 该项目结构

```
boss-simulator/
├── 1_generate_stories_and_tasks.py   # 步骤1：拆 story / 拆 task
├── 2_go_to_work.py                   # 步骤2：并行开发
├── start.py                          # Web 看板 / 脚本入口
├── boss/                             # 核心 Python 包
└── docs/
    ├── archived_files/               # 供 AI 翻找的归档文件
    ├── requirement_knowledges/
    │   ├── neccesary/                # 每次任务执行都必看的需求知识
    │   └── doing/                    # 当前待实现需求 / 待修复 bug
    └── tech_knowledges/
        └── neccesary/                # 每次任务执行都必看的技术知识 / AI rules
```

运行时状态在 `boss-simulator/.boss/`（已 gitignore），包含：

- `.boss/board.sqlite` —— 进度看板
- `.boss/logs/` —— 每次 AI 调用的输入/输出日志
- `.boss/runs/` —— 锁文件、运行态等

任务 worktree 属于被开发的目标仓库，统一创建在目标仓库外层 `.boss/worktrees/`（也应 gitignore），例如 `<target-root>/.boss/worktrees/task-2`。

## 该项目设计原则

- 简洁、易理解、易用。
- 解放双手优先：相信 AI；只要跑通自动化测试就允许合入，遗留问题以 bug 形式重新进入看板。
- 不做需求/技术评审，不做自动重试。
