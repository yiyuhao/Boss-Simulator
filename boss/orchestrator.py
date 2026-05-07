"""调度核心：拆解阶段（步骤1）与并行开发阶段（步骤2）。"""

from __future__ import annotations

import os
import socket
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from . import config, git_ops, knowledge, prompts
from .ai_agent import AgentError, BaseAgent, build_agent
from .db import Board
from .logging_utils import get_console_logger
from .models import Story, Task


logger = get_console_logger()


def _operator_tag(suffix: str = "") -> str:
    base = f"{socket.gethostname()}:{os.getpid()}"
    if suffix:
        return f"{base}:{suffix}"
    return base


# ============================================================
# 步骤1：拆 story 与 task
# ============================================================

def run_split(
    agent_kind: str,
    engineer_num: int,
    reset_board: bool = False,
    target_root: Optional[Path] = None,
) -> None:
    """步骤1：先拆 story，再并发拆 task。"""
    if target_root is not None:
        config.set_target_root(target_root)
    active_target_root = config.require_target_root()
    config.ensure_runtime_dirs()
    config.ensure_docs_dirs()

    if knowledge.doing_is_empty():
        raise SystemExit(
            f"docs/requirement_knowledges/doing 必须非空（请先放入待实现的需求/bug 文档）"
        )

    agent = build_agent(agent_kind)
    board = Board()
    try:
        if reset_board:
            board.reset_progress()
            logger.warning("[reset] 已清空 story/task 看板数据。")

        kb_text = knowledge.render_knowledge(cwd=active_target_root)
        doing_text = knowledge.render_knowledge(
            knowledge.load_doing_files(),
            cwd=active_target_root,
        )
        background_text = knowledge.render_knowledge(
            knowledge.load_background_knowledge_files(),
            cwd=active_target_root,
        )
        _split_stories(board, agent, doing_text, background_text, active_target_root)
        _split_tasks_for_pending_stories(
            board,
            agent_kind,
            engineer_num,
            kb_text,
            doing_text,
            active_target_root,
        )
    finally:
        board.close()


def _split_stories(
    board: Board,
    agent: BaseAgent,
    doing_text: str,
    background_text: str,
    target_root: Path,
) -> None:
    existing = board.list_stories()
    prompt = prompts.build_split_story_prompt(doing_text, background_text, existing)
    logger.info("[split-story] 调用 %s 拆 story（已有 %d 个）...", agent.name, len(existing))
    data = agent.run_structured(prompt, purpose="split-story", cwd=target_root)
    new_stories = data.get("new_stories") or []
    if not isinstance(new_stories, list):
        raise SystemExit(f"AI 返回的 new_stories 不是列表: {data!r}")

    if not new_stories:
        logger.info("[split-story] 无新增 story。")
        return

    existing_names = {s.name: s.id for s in existing}
    idx_to_id: Dict[int, int] = {}
    inserted = 0
    for idx, s in enumerate(new_stories):
        if not isinstance(s, dict):
            continue
        name = (s.get("name") or "").strip()
        if not name:
            continue
        if name in existing_names:
            idx_to_id[idx] = existing_names[name]
            continue
        type_ = s.get("type") or "feature"
        if type_ not in ("feature", "bug"):
            type_ = "feature"
        dep_idx_raw = s.get("depend_on_story_indexes") or []
        deps: List[int] = []
        for di in dep_idx_raw:
            try:
                di_int = int(di)
            except (TypeError, ValueError):
                continue
            if di_int in idx_to_id:
                deps.append(idx_to_id[di_int])
        desc = s.get("desc") or ""
        expected_deliverables = s.get("expected_deliverables") or ""
        if not isinstance(expected_deliverables, str):
            expected_deliverables = str(expected_deliverables)
        sid = board.insert_story(
            name=name,
            type_=type_,
            depend_on_story_ids=deps,
            desc=desc,
            expected_deliverables=expected_deliverables,
        )
        existing_names[name] = sid
        idx_to_id[idx] = sid
        inserted += 1
        logger.info("[split-story] + story #%d %s", sid, name)
    logger.info("[split-story] 新增 %d 个 story。", inserted)


def _split_tasks_for_pending_stories(
    board: Board,
    agent_kind: str,
    engineer_num: int,
    kb_text: str,
    doing_text: str,
    target_root: Path,
) -> None:
    """对每个"还没有任何 task"的非已删除 story 拆 task。

    需求文档要求：每个 story 至少关联一个 task。
    因此我们以"无 task"作为"未拆 task"的判定信号。
    """
    all_active_stories: List[Story] = [
        s for s in board.list_stories()
        if s.status != config.StoryStatus.DELETED.value
    ]
    targets: List[Story] = [
        s for s in all_active_stories if not board.list_tasks(story_id=s.id)
    ]

    if not targets:
        logger.info("[split-task] 没有需要拆 task 的 story。")
        return

    logger.info(
        "[split-task] 共 %d 个 story 待拆，使用 %d 个工程师并发。",
        len(targets),
        max(1, engineer_num),
    )

    def worker(story: Story) -> Tuple[Story, Optional[dict], Optional[str]]:
        agent = build_agent(agent_kind)
        prompt = prompts.build_split_task_prompt(
            kb_text,
            story,
            all_active_stories,
            doing_text,
        )
        try:
            data = agent.run_structured(
                prompt,
                purpose=f"split-task-story-{story.id}",
                cwd=target_root,
            )
            return story, data, None
        except Exception as e:
            return story, None, str(e)

    pool = ThreadPoolExecutor(max_workers=max(1, engineer_num), thread_name_prefix="split-task")
    futures = [pool.submit(worker, s) for s in targets]
    try:
        for f in as_completed(futures):
            story, data, err = f.result()
            if err or data is None:
                logger.error("[split-task] story #%d 拆 task 失败: %s", story.id, err)
                continue
            _persist_tasks_for_story(board, story, data)
    finally:
        pool.shutdown(wait=True)


def _persist_tasks_for_story(board: Board, story: Story, data: dict) -> None:
    tasks_raw = data.get("tasks") or []
    if not isinstance(tasks_raw, list) or not tasks_raw:
        logger.warning("[split-task] story #%d 未返回任何 task，跳过。", story.id)
        return

    completed_idx: Set[int] = set()
    for v in data.get("completed_task_indexes") or []:
        try:
            completed_idx.add(int(v))
        except (TypeError, ValueError):
            continue
    is_story_done = bool(data.get("is_story_done"))

    # 按数组顺序写入，建立 idx -> 真实 id 的映射，再翻译依赖
    idx_to_id: Dict[int, int] = {}
    for idx, t in enumerate(tasks_raw):
        if not isinstance(t, dict):
            continue
        name = (t.get("name") or "").strip()
        if not name:
            continue
        desc = t.get("desc") or ""
        expected_deliverables = t.get("expected_deliverables") or ""
        if not isinstance(expected_deliverables, str):
            expected_deliverables = str(expected_deliverables)
        dep_idx_raw = t.get("depend_on_task_indexes") or []
        deps: List[int] = []
        for di in dep_idx_raw:
            try:
                di_int = int(di)
            except (TypeError, ValueError):
                continue
            if di_int in idx_to_id:
                deps.append(idx_to_id[di_int])
        status = (
            config.TaskStatus.DONE.value
            if (idx in completed_idx or is_story_done)
            else config.TaskStatus.PENDING.value
        )
        tid = board.insert_task(
            story_id=story.id,
            name=name,
            desc=desc,
            depend_on_task_ids=deps,
            status=status,
            expected_deliverables=expected_deliverables,
        )
        idx_to_id[idx] = tid
        logger.info(
            "[split-task] story #%d + task #%d (%s) %s",
            story.id,
            tid,
            status,
            name,
        )

    if is_story_done:
        board.update_story_status(story.id, config.StoryStatus.DONE.value)
        logger.info("[split-task] story #%d 已实现，标记为 done。", story.id)


# ============================================================
# 步骤2：并行开发
# ============================================================

def _ready_story_ids(board: Board) -> Set[int]:
    """前置依赖全部 done（或为空）的非已删除/非已完成 story。"""
    stories = board.list_stories()
    done_ids = {s.id for s in stories if s.status == config.StoryStatus.DONE.value}
    ready: Set[int] = set()
    for s in stories:
        if s.status in (config.StoryStatus.DONE.value, config.StoryStatus.DELETED.value):
            continue
        if all(dep in done_ids for dep in s.depend_on_story_ids):
            ready.add(s.id)
    return ready


def _ready_tasks(board: Board) -> List[Task]:
    """ready story 下、依赖全部 done 的 pending task，按 id 升序。"""
    ready_story_ids = _ready_story_ids(board)
    if not ready_story_ids:
        return []
    all_tasks = board.list_tasks()
    done_task_ids = {t.id for t in all_tasks if t.status == config.TaskStatus.DONE.value}
    out: List[Task] = []
    for t in all_tasks:
        if t.story_id not in ready_story_ids:
            continue
        if t.status != config.TaskStatus.PENDING.value:
            continue
        if not all(dep in done_task_ids for dep in t.depend_on_task_ids):
            continue
        out.append(t)
    out.sort(key=lambda x: x.id)
    return out


def _collect_upstream_deliverables(board: Board, story: Story, task: Task) -> str:
    """收集当前 task 直接依赖和跨 story 依赖的已完成交付清单。"""
    candidates: List[Task] = []
    for dep_id in task.depend_on_task_ids:
        dep_task = board.get_task(dep_id)
        if dep_task is not None:
            candidates.append(dep_task)
    for dep_story_id in story.depend_on_story_ids:
        candidates.extend(board.list_tasks(story_id=dep_story_id))

    sections: List[str] = []
    seen: Set[int] = set()
    for upstream_task in candidates:
        if upstream_task.id in seen:
            continue
        seen.add(upstream_task.id)
        if upstream_task.status != config.TaskStatus.DONE.value:
            continue
        body = (
            upstream_task.actual_deliverables
            or upstream_task.expected_deliverables
            or ""
        ).strip()
        if not body:
            continue
        sections.append(f"### 来自 task #{upstream_task.id} ({upstream_task.name})\n\n{body}")

    if not sections:
        return "(无上游交付清单)"
    return "\n\n".join(sections)


def _maybe_complete_story(board: Board, story_id: int) -> None:
    tasks = board.list_tasks(story_id=story_id)
    if not tasks:
        return
    if all(t.status == config.TaskStatus.DONE.value for t in tasks):
        board.update_story_status(story_id, config.StoryStatus.DONE.value)
        logger.info("[story] story #%d 全部 task 完成，标记为 done。", story_id)


def _cleanup_failed_task_residue(board: Board, repo_root: Path) -> None:
    """清理本工具可确认归属的失败 task worktree/分支残留。"""
    for task in board.list_tasks():
        if task.status != config.TaskStatus.FAILED.value:
            continue
        branch = git_ops.branch_name_for_task(task.id, task.name)
        for worktree_dir in git_ops.worktree_dirs_for_task(task.id):
            if not worktree_dir.exists() and worktree_dir != git_ops.worktree_dir_for_task(task.id):
                continue
            logger.info(
                "[cleanup] remove failed task residue task #%d worktree=%s branch=%s",
                task.id,
                worktree_dir,
                branch,
            )
            git_ops.cleanup_worktree(repo_root, branch, worktree_dir)


def _controller_paths_inside_repo(repo_root: Path) -> List[str]:
    """Repo-relative controller paths that should not make target startup dirty.

    The controller may live inside the target repository and its docs/runtime are
    inputs to this tool. Task implementation still happens in target worktrees.
    """
    try:
        rel = config.CONTROL_ROOT.absolute().relative_to(repo_root.absolute())
    except ValueError:
        embedded = repo_root / config.CONTROL_ROOT.name
        try:
            if embedded.exists() and embedded.resolve() == config.CONTROL_ROOT.resolve():
                return [embedded.relative_to(repo_root).as_posix()]
        except (OSError, ValueError):
            return []
        return []
    if not rel.parts:
        return []
    return [rel.as_posix()]


def _target_worktree_is_clean(repo_root: Path) -> bool:
    ignored_paths = _controller_paths_inside_repo(repo_root)
    dirty_lines = git_ops.status_short(repo_root, ignored_paths=ignored_paths)
    if not dirty_lines:
        return True
    logger.error("[work] 目标仓库存在未提交改动，停止启动新任务：%s", repo_root)
    for line in dirty_lines[:20]:
        logger.error("[work] dirty: %s", line)
    if len(dirty_lines) > 20:
        logger.error("[work] dirty: ... 另有 %d 条。", len(dirty_lines) - 20)
    logger.error("[work] 请先提交、暂存或清理这些改动后再运行步骤2。")
    return False


def _path_is_same_or_child(path: str, root: str) -> bool:
    normalized = path.replace("\\", "/").strip("/")
    root_norm = root.replace("\\", "/").strip("/")
    if not normalized or not root_norm:
        return False
    return normalized == root_norm or normalized.startswith(root_norm + "/")


def _forbidden_delivery_roots(repo_root: Path) -> List[str]:
    roots = [".boss", ".git"]
    roots.extend(_controller_paths_inside_repo(repo_root))
    out: List[str] = []
    seen: Set[str] = set()
    for root in roots:
        normalized = root.replace("\\", "/").strip("/")
        if not normalized:
            continue
        key = normalized.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(normalized)
    return out


def _validate_task_delivery_paths(
    repo_root: Path,
    worktree_dir: Path,
    base_branch: str,
) -> None:
    """Reject task output that escapes into controller/runtime or gitlink paths."""
    forbidden_roots = _forbidden_delivery_roots(repo_root)
    changed_paths = git_ops.status_paths(worktree_dir)
    changed_paths.extend(git_ops.changed_paths_since(worktree_dir, base_branch))
    gitlink_paths = git_ops.changed_gitlink_paths(worktree_dir, base_branch)

    violations: List[str] = []
    seen: Set[str] = set()
    for path in changed_paths:
        normalized = path.replace("\\", "/").strip("/")
        if not normalized:
            continue
        for root in forbidden_roots:
            if _path_is_same_or_child(normalized, root):
                message = f"{normalized} 落在禁止交付目录 {root}/"
                if message not in seen:
                    seen.add(message)
                    violations.append(message)
                break
    for path in gitlink_paths:
        normalized = path.replace("\\", "/").strip("/")
        if not normalized:
            continue
        message = f"{normalized} 是 gitlink/submodule 变更"
        if message not in seen:
            seen.add(message)
            violations.append(message)

    if not violations:
        return
    rendered = "; ".join(violations[:8])
    if len(violations) > 8:
        rendered += f"; ... 另有 {len(violations) - 8} 项"
    raise AgentError(
        "任务交付必须写入当前目标仓库根目录下的普通文件，"
        "不能写入控制器目录、运行时目录或子模块: "
        + rendered
    )


def _render_actual_deliverables_from_diff(
    worktree_dir: Path,
    base_branch: str,
) -> str:
    changes = git_ops.changed_name_status_since(worktree_dir, base_branch)
    if not changes:
        return ""
    verbs = {
        "A": "新增",
        "C": "新增",
        "D": "删除",
        "M": "修改",
        "R": "重命名",
        "T": "修改",
        "U": "修改",
        "X": "修改",
    }
    lines: List[str] = []
    for status, path in changes:
        verb = verbs.get(status[:1], "修改")
        lines.append(f"{verb}：{path}")
    return "\n".join(lines)


def _task_label(task: Task) -> str:
    return f"task #{task.id} ({task.name})"


def _task_commit_message(task: Task) -> str:
    subject = task.name.strip() or f"task #{task.id}"
    body = task.desc.strip()
    if not body:
        return subject
    return f"{subject}\n\n{body}"


def _blocked_reasons(
    task: Task,
    story_by_id: Dict[int, Story],
    task_by_id: Dict[int, Task],
    ready_story_ids: Set[int],
) -> List[str]:
    reasons: List[str] = []
    story = story_by_id.get(task.story_id)
    if story is None:
        reasons.append(f"story #{task.story_id} 不存在")
    elif story.id not in ready_story_ids:
        if story.status in (config.StoryStatus.DONE.value, config.StoryStatus.DELETED.value):
            reasons.append(f"story 状态为 {story.status}")
        else:
            missing_story_deps = []
            for dep_id in story.depend_on_story_ids:
                dep_story = story_by_id.get(dep_id)
                dep_status = dep_story.status if dep_story else "missing"
                if dep_status != config.StoryStatus.DONE.value:
                    missing_story_deps.append(f"story #{dep_id}={dep_status}")
            reasons.append(
                "story 前置未完成: " + ", ".join(missing_story_deps)
                if missing_story_deps
                else "story 不可分配"
            )

    unfinished_task_deps = []
    for dep_id in task.depend_on_task_ids:
        dep_task = task_by_id.get(dep_id)
        dep_status = dep_task.status if dep_task else "missing"
        if dep_status != config.TaskStatus.DONE.value:
            unfinished_task_deps.append(f"task #{dep_id}={dep_status}")
    if unfinished_task_deps:
        reasons.append("task 前置未完成: " + ", ".join(unfinished_task_deps))
    return reasons or ["未知阻塞原因"]


def _log_no_assignable_tasks(board: Board) -> int:
    stories = board.list_stories()
    tasks = board.list_tasks()
    if not tasks:
        logger.info("[work] 看板中没有 task，退出。")
        return 0

    pending = [t for t in tasks if t.status == config.TaskStatus.PENDING.value]
    running = [t for t in tasks if t.status == config.TaskStatus.RUNNING.value]
    failed_tasks = [t for t in tasks if t.status == config.TaskStatus.FAILED.value]
    done = [t for t in tasks if t.status == config.TaskStatus.DONE.value]

    if len(done) == len(tasks):
        logger.info("[work] 全部 task 已完成，退出。")
        return 0

    story_by_id = {s.id: s for s in stories}
    task_by_id = {t.id: t for t in tasks}
    ready_story_ids = _ready_story_ids(board)

    logger.error(
        "[work] 无可分配任务：total=%d pending=%d running=%d failed=%d done=%d。",
        len(tasks),
        len(pending),
        len(running),
        len(failed_tasks),
        len(done),
    )
    if failed_tasks:
        failed_summary = ", ".join(_task_label(t) for t in failed_tasks[:8])
        if len(failed_tasks) > 8:
            failed_summary += f", ... 另有 {len(failed_tasks) - 8} 个"
        logger.error("[work] 存在 failed task，默认不会自动重试：%s", failed_summary)
        logger.error("[work] 如需重试失败任务，请重新运行并传入 --retry-failed。")
    if running:
        running_summary = ", ".join(_task_label(t) for t in running[:8])
        if len(running) > 8:
            running_summary += f", ... 另有 {len(running) - 8} 个"
        logger.error("[work] 存在 running task 但当前进程没有 worker：%s", running_summary)
    for task in pending[:10]:
        reasons = "; ".join(_blocked_reasons(task, story_by_id, task_by_id, ready_story_ids))
        logger.error("[work] pending %s blocked: %s", _task_label(task), reasons)
    if len(pending) > 10:
        logger.error("[work] pending blocked: ... 另有 %d 个。", len(pending) - 10)
    return 1


def _reset_failed_tasks_for_retry(board: Board) -> int:
    count = board.reset_failed_tasks_for_retry()
    if count:
        logger.warning("[retry] 已将 %d 个 failed task 重置为 pending。", count)
    else:
        logger.info("[retry] 没有 failed task 需要重置。")
    return count


def run_work(
    agent_kind: str,
    max_task_num: int,
    engineer_num: int,
    target_root: Optional[Path] = None,
    retry_failed: bool = False,
) -> int:
    """步骤2：并行开发循环。"""
    if target_root is not None:
        config.set_target_root(target_root)
    active_target_root = config.require_target_root()
    config.ensure_runtime_dirs()
    repo_root = git_ops.get_repo_root(active_target_root)
    base_branch = git_ops.current_branch(repo_root)
    logger.info(
        "[work] base_branch=%s repo=%s engineer_num=%d max_task_num=%d agent=%s retry_failed=%s",
        base_branch,
        repo_root,
        engineer_num,
        max_task_num,
        agent_kind,
        retry_failed,
    )

    board = Board()

    exit_code = 0
    try:
        _cleanup_failed_task_residue(board, repo_root)
    except git_ops.GitError as e:
        logger.error("[cleanup] 清理失败 task 残留失败，停止步骤2：%s", e)
        board.close()
        logger.info("[work] 结束：成功 0，失败 0，退出码 1。")
        return 1
    if retry_failed:
        if not _target_worktree_is_clean(repo_root):
            board.close()
            logger.info("[work] 结束：成功 0，失败 0，退出码 1。")
            return 1
        _reset_failed_tasks_for_retry(board)

    if _ready_tasks(board) and not _target_worktree_is_clean(repo_root):
        board.close()
        logger.info("[work] 结束：成功 0，失败 0，退出码 1。")
        return 1

    completed = 0
    failed = 0
    in_flight: Dict[Future, Task] = {}
    pool = ThreadPoolExecutor(max_workers=max(1, engineer_num), thread_name_prefix="worker")

    try:
        while completed < max_task_num:
            # 1. 在并发上限内，尽量再分配新 task
            while len(in_flight) < engineer_num and completed + len(in_flight) < max_task_num:
                claimed = _try_claim_one_task(board)
                if claimed is None:
                    break
                story, task = claimed
                fut = pool.submit(
                    _run_one_task,
                    repo_root,
                    base_branch,
                    agent_kind,
                    story.id,
                    task.id,
                )
                in_flight[fut] = task
                logger.info(
                    "[work] claim task #%d (%s) story #%d (%s)",
                    task.id, task.name, story.id, story.name,
                )

            # 2. 没法再分配且没有 in_flight，说明无 ready task 可做了
            if not in_flight:
                exit_code = _log_no_assignable_tasks(board)
                break

            # 3. 等待任意 worker 结束
            done_futs = _wait_any(list(in_flight.keys()))
            for fut in done_futs:
                task = in_flight.pop(fut)
                try:
                    ok = fut.result()
                except Exception as e:
                    logger.exception("[work] task #%d worker 异常: %s", task.id, e)
                    ok = False
                if ok:
                    completed += 1
                    _maybe_complete_story(board, task.story_id)
                else:
                    failed += 1
        # while 结束
    finally:
        # 等待全部 in_flight 完成
        for fut in list(in_flight.keys()):
            try:
                ok = fut.result()
            except Exception:
                ok = False
            task = in_flight.pop(fut)
            if ok:
                completed += 1
                _maybe_complete_story(board, task.story_id)
            else:
                failed += 1
        pool.shutdown(wait=True)
        board.close()

    if failed and exit_code == 0:
        exit_code = 1
    logger.info("[work] 结束：成功 %d，失败 %d，退出码 %d。", completed, failed, exit_code)
    return exit_code


def _wait_any(futures: List[Future], timeout: float = 1.0) -> List[Future]:
    """等待 futures 中任意一个完成；阻塞最多 timeout 秒。"""
    while True:
        done = [f for f in futures if f.done()]
        if done:
            return done
        time.sleep(timeout)


_claim_lock = threading.Lock()


def _try_claim_one_task(board: Board) -> Optional[Tuple[Story, Task]]:
    """从 ready 列表中抢占一个 task；同时把所属 story 置为 running。

    使用进程内锁串行化"挑选 + 抢占"，避免重复分配。
    """
    with _claim_lock:
        for t in _ready_tasks(board):
            if not board.claim_task(t.id, _operator_tag(f"task-{t.id}")):
                continue
            story = board.get_story(t.story_id)
            if story and story.status != config.StoryStatus.RUNNING.value:
                board.update_story_status(
                    t.story_id,
                    config.StoryStatus.RUNNING.value,
                    operator=_operator_tag(f"story-{t.story_id}"),
                )
            task = board.get_task(t.id)
            if not (story and task):
                continue
            return story, task
    return None


def _ensure_worktree_rebased(
    agent: BaseAgent,
    task: Task,
    worktree_dir: Path,
    base_branch: str,
) -> None:
    ok_rebase, status_text = git_ops.rebase_onto_base(worktree_dir, base_branch)
    if ok_rebase:
        return

    logger.warning("[task #%d] rebase 冲突，调用 agent 解决。", task.id)
    conflict_prompt = prompts.build_conflict_prompt(task, status_text)
    resolved = agent.run_dev(
        conflict_prompt,
        purpose=f"resolve-conflict-task-{task.id}",
        cwd=worktree_dir,
    )
    if not resolved:
        git_ops.abort_rebase(worktree_dir)
        raise AgentError("agent 解决冲突失败")

    git_ops.auto_commit_pending_changes(
        worktree_dir,
        message=_task_commit_message(task),
    )

    ok2, status2 = git_ops.rebase_onto_base(worktree_dir, base_branch)
    if not ok2:
        git_ops.abort_rebase(worktree_dir)
        raise AgentError("rebase 仍未完成: " + status2[:500])


def _merge_task_branch_with_retry(
    repo_root: Path,
    base_branch: str,
    branch: str,
    worktree_dir: Path,
    task: Task,
    agent: BaseAgent,
) -> None:
    _ensure_worktree_rebased(agent, task, worktree_dir, base_branch)
    _validate_task_delivery_paths(repo_root, worktree_dir, base_branch)

    for attempt in range(1, 3):
        logger.info(
            "[task #%d] merging %s into %s (attempt %d)",
            task.id,
            branch,
            base_branch,
            attempt,
        )
        ok_merge, merge_status = git_ops.try_merge_into_base(
            repo_root,
            base_branch,
            branch,
        )
        if ok_merge:
            return
        if attempt == 2:
            raise git_ops.GitError(merge_status)

        logger.warning(
            "[task #%d] merge 失败，已清理主 worktree merge 状态；"
            "回到 task worktree rebase 后重试: %s",
            task.id,
            merge_status[:500],
        )
        _ensure_worktree_rebased(agent, task, worktree_dir, base_branch)


def _run_one_task(
    repo_root: Path,
    base_branch: str,
    agent_kind: str,
    story_id: int,
    task_id: int,
) -> bool:
    """单个 worker 的完整流程。返回 True 表示成功（task 已 done）。"""
    board = Board()
    branch: Optional[str] = None
    worktree_dir: Optional[Path] = None
    try:
        story = board.get_story(story_id)
        task = board.get_task(task_id)
        if story is None or task is None:
            logger.error("[task #%s] 找不到 story/task 记录。", task_id)
            return False

        agent = build_agent(agent_kind)

        with git_ops.merge_lock():
            logger.info("[task #%d] git lock acquired for worktree setup", task_id)
            branch, worktree_dir = git_ops.make_branch_and_worktree(
                repo_root=repo_root,
                base_branch=base_branch,
                task_id=task_id,
                task_name=task.name,
            )
        logger.info(
            "[task #%d] worktree=%s branch=%s",
            task_id, worktree_dir, branch,
        )

        # 1. 调 agent 执行开发
        kb_text = knowledge.render_knowledge(
            cwd=worktree_dir,
            exclude_project_rules=True,
        )
        doing_text = knowledge.render_knowledge(
            knowledge.load_doing_files(),
            cwd=worktree_dir,
        )
        all_active_stories = [
            s for s in board.list_stories()
            if s.status != config.StoryStatus.DELETED.value
        ]
        sibling_tasks = board.list_tasks(story_id=story.id)
        project_rules = knowledge.render_project_rules()
        upstream_text = _collect_upstream_deliverables(board, story, task)
        handoff_path = config.handoff_path_for_task(task_id)
        handoff_path.parent.mkdir(parents=True, exist_ok=True)
        if handoff_path.exists():
            handoff_path.unlink()
        dev_prompt = prompts.build_dev_prompt(
            kb_text,
            story,
            task,
            all_active_stories,
            sibling_tasks,
            doing_text,
            project_rules,
            upstream_deliverables_text=upstream_text,
            handoff_path=str(handoff_path),
        )
        ok = agent.run_dev(dev_prompt, purpose=f"dev-task-{task_id}", cwd=worktree_dir)
        if not ok:
            raise AgentError(f"agent 退出码非 0")

        # 2. 兜底：未提交就自动 commit
        _validate_task_delivery_paths(repo_root, worktree_dir, base_branch)
        git_ops.auto_commit_pending_changes(
            worktree_dir,
            message=_task_commit_message(task),
        )
        _validate_task_delivery_paths(repo_root, worktree_dir, base_branch)

        if not git_ops.worktree_has_new_commits(worktree_dir, base_branch):
            raise AgentError("worktree 没有新提交，视为失败")

        actual_deliverables = ""
        try:
            if handoff_path.is_file():
                actual_deliverables = handoff_path.read_text(encoding="utf-8").strip()
            else:
                logger.warning("[task #%d] 未发现 handoff 文件: %s", task_id, handoff_path)
        except OSError as e:
            logger.warning("[task #%d] 读取 handoff 文件失败: %s", task_id, e)
        if not actual_deliverables:
            actual_deliverables = _render_actual_deliverables_from_diff(
                worktree_dir,
                base_branch,
            )
            if actual_deliverables:
                logger.warning(
                    "[task #%d] handoff 交付清单为空，已用 git diff 生成实际交付清单。",
                    task_id,
                )
            else:
                raise AgentError("handoff 交付清单为空，且无法从 git diff 生成实际交付清单")
        board.update_task_deliverables(task_id, actual_deliverables)

        # 3. 全局合并锁内：rebase + merge + 清理
        with git_ops.merge_lock():
            logger.info(
                "[task #%d] merge lock acquired base=%s(%s) branch=%s(%s)",
                task_id,
                base_branch,
                git_ops.head_commit(repo_root)[:12],
                branch,
                git_ops.head_commit(worktree_dir)[:12],
            )
            _merge_task_branch_with_retry(
                repo_root,
                base_branch,
                branch,
                worktree_dir,
                task,
                agent,
            )
            git_ops.cleanup_worktree(repo_root, branch, worktree_dir)
            branch = None
            worktree_dir = None

        board.update_task_status(task_id, config.TaskStatus.DONE.value)
        logger.info("[task #%d] DONE", task_id)
        return True

    except Exception as e:
        logger.error("[task #%s] 失败: %s", task_id, e)
        board.update_task_status(task_id, config.TaskStatus.FAILED.value)
        if branch is not None and worktree_dir is not None:
            try:
                with git_ops.merge_lock():
                    logger.info(
                        "[task #%d] git lock acquired for failed worktree cleanup",
                        task_id,
                    )
                    git_ops.cleanup_worktree(repo_root, branch, worktree_dir)
            except Exception as cleanup_error:
                logger.warning(
                    "[task #%s] 清理失败残留失败: %s",
                    task_id,
                    cleanup_error,
                )
        return False
    finally:
        board.close()
