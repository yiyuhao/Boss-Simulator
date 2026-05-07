#!/usr/bin/env python3
"""Regression checks for the Story/Task board view."""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def _seed_board(db_path: Path) -> None:
    from boss.db import Board

    board = Board(db_path)
    try:
        login_story = board.insert_story(
            name="邮箱密码登录",
            type_="feature",
            depend_on_story_ids=[],
            desc="用户使用邮箱和密码登录。",
            expected_deliverables="用户完成登录后获得会话令牌。",
        )
        board.update_story_status(login_story, "done")
        login_task = board.insert_task(
            story_id=login_story,
            name="实现登录接口",
            desc="新增 backend login API。",
            depend_on_task_ids=[],
            status="done",
            expected_deliverables="提供 backend login API。",
        )
        board.update_task_deliverables(login_task, "已提供 POST /login。")
        board.insert_task(
            story_id=login_story,
            name="登录接口测试",
            desc="覆盖正常和异常路径。",
            depend_on_task_ids=[1],
            status="done",
            expected_deliverables="覆盖登录接口正常和异常路径。",
        )

        board_story = board.insert_story(
            name="只读看板页面",
            type_="feature",
            depend_on_story_ids=[login_story],
            desc="展示全部 story 与 task，不能编辑。",
            expected_deliverables="页面展示 story 与 task 交付产物。",
        )
        board.update_story_status(board_story, "running")
        board.insert_task(
            story_id=board_story,
            name="实现只读 Web 页面",
            desc="支持搜索、筛选和分页。",
            depend_on_task_ids=[],
            status="running",
            expected_deliverables="展示交付产物字段。",
        )
        board.insert_task(
            story_id=board_story,
            name="修复失败状态展示",
            desc="failed task 应显示红色状态。",
            depend_on_task_ids=[],
            status="failed",
            expected_deliverables="failed task 应显示红色状态。",
        )
    finally:
        board.close()


def _read_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def _request_json(url: str, *, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _read_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.read().decode("utf-8")


def _load_start_script(repo_root: Path):
    spec = importlib.util.spec_from_file_location(
        "start_script",
        repo_root / "start.py",
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_action_scripts(project_root: Path) -> None:
    (project_root / "fake_split.py").write_text(
        "\n".join(
            [
                "import argparse",
                "import os",
                "import time",
                "parser = argparse.ArgumentParser()",
                "parser.add_argument('--engineer-num', type=int, required=True)",
                "parser.add_argument('--agent', required=True)",
                "parser.add_argument('--reset-board', action='store_true')",
                "parser.add_argument('--target-root', required=True)",
                "args = parser.parse_args()",
                "env_target = os.environ.get('BOSS_TARGET_ROOT')",
                "print(f'split agent={args.agent} engineer={args.engineer_num} reset={args.reset_board} target={args.target_root} env={env_target}', flush=True)",
                "time.sleep(0.8)",
            ]
        ),
        encoding="utf-8",
    )
    (project_root / "fake_work.py").write_text(
        "\n".join(
            [
                "import argparse",
                "import os",
                "from pathlib import Path",
                "parser = argparse.ArgumentParser()",
                "parser.add_argument('--max-task-num', type=int, required=True)",
                "parser.add_argument('--engineer-num', type=int, required=True)",
                "parser.add_argument('--agent', required=True)",
                "parser.add_argument('--target-root', required=True)",
                "parser.add_argument('--retry-failed', action='store_true')",
                "args = parser.parse_args()",
                "env_target = os.environ.get('BOSS_TARGET_ROOT')",
                "log_dir = Path.cwd() / 'agent-logs'",
                "log_dir.mkdir(parents=True, exist_ok=True)",
                "agent_log = log_dir / 'fake-codex-dev-task-3.log'",
                "agent_log.write_text('\\n'.join([",
                "    '# agent: codex',",
                "    '# purpose: dev-task-3',",
                "    '# return_code: running',",
                "    '',",
                "    '===== LIVE OUTPUT =====',",
                "    '[stderr] agent detail line',",
                "]), encoding='utf-8')",
                "print(f'[codex] running (dev-task-3) pid=123 live_log={agent_log}', flush=True)",
                "print(f'[codex] still running (dev-task-3) pid=123 live_log={agent_log}', flush=True)",
                "print(f'work agent={args.agent} max={args.max_task_num} engineer={args.engineer_num} retry={args.retry_failed} target={args.target_root} env={env_target}', flush=True)",
            ]
        ),
        encoding="utf-8",
    )
    (project_root / "fake_hang.py").write_text(
        "\n".join(
            [
                "import time",
                "print('hang started', flush=True)",
                "time.sleep(30)",
            ]
        ),
        encoding="utf-8",
    )
    (project_root / "fake_quick.py").write_text(
        "\n".join(
            [
                "print('quick done', flush=True)",
            ]
        ),
        encoding="utf-8",
    )


def _test_actions() -> dict:
    return {
        "generate-stories-and-tasks": {
            "id": "generate-stories-and-tasks",
            "title": "步骤1：拆 Story / Task",
            "script": "fake_split.py",
            "requires_target_root": True,
            "target_root_flag": "--target-root",
            "description": "测试拆分脚本。",
            "button_label": "执行拆分",
            "params": [
                {
                    "name": "engineer_num",
                    "flag": "--engineer-num",
                    "label": "工程师数量",
                    "type": "int",
                    "default": 1,
                    "min": 1,
                    "note": "必须 >= 1。",
                },
                {
                    "name": "agent",
                    "flag": "--agent",
                    "label": "AI Agent",
                    "type": "choice",
                    "default": "codex",
                    "choices": ["claude", "codex"],
                    "note": "测试 agent 选择。",
                },
                {
                    "name": "reset_board",
                    "flag": "--reset-board",
                    "label": "重置看板",
                    "type": "bool",
                    "default": False,
                    "note": "测试布尔参数。",
                },
            ],
        },
        "go-to-work": {
            "id": "go-to-work",
            "title": "步骤2：并行开发",
            "script": "fake_work.py",
            "requires_target_root": True,
            "target_root_flag": "--target-root",
            "description": "测试开发脚本。",
            "button_label": "开始开发",
            "params": [
                {
                    "name": "max_task_num",
                    "flag": "--max-task-num",
                    "label": "最多任务数",
                    "type": "int",
                    "default": 100,
                    "min": 1,
                    "note": "必须 >= 1。",
                },
                {
                    "name": "engineer_num",
                    "flag": "--engineer-num",
                    "label": "并发工程师",
                    "type": "int",
                    "default": 1,
                    "min": 1,
                    "note": "必须 >= 1。",
                },
                {
                    "name": "agent",
                    "flag": "--agent",
                    "label": "AI Agent",
                    "type": "choice",
                    "default": "codex",
                    "choices": ["claude", "codex"],
                    "note": "测试 agent 选择。",
                },
                {
                    "name": "target_root",
                    "flag": "--target-root",
                    "label": "目标仓库",
                    "type": "path",
                    "default": "",
                    "default_from_target_root": True,
                    "note": "测试目标仓库路径。",
                },
                {
                    "name": "retry_failed",
                    "flag": "--retry-failed",
                    "label": "重试失败任务",
                    "type": "bool",
                    "default": False,
                    "note": "测试重试失败任务。",
                },
            ],
        },
    }


def _stop_test_actions() -> dict:
    return {
        "go-to-work": {
            "id": "go-to-work",
            "title": "步骤2：并行开发",
            "script": "fake_hang.py",
            "requires_target_root": False,
            "description": "测试停止长时间运行脚本。",
            "button_label": "开始长运行",
            "params": [],
        },
        "quick-run": {
            "id": "quick-run",
            "title": "快速脚本",
            "script": "fake_quick.py",
            "requires_target_root": False,
            "description": "测试停止后可继续启动。",
            "button_label": "快速执行",
            "params": [],
        },
    }


def _wait_for_run(base: str, run_id: str) -> dict:
    encoded = urllib.parse.quote(run_id)
    for _ in range(60):
        code, payload = _request_json(base + f"/api/runs/{encoded}")
        assert code == 200, payload
        run = payload["run"]
        if run["status"] not in {"starting", "running", "stopping"}:
            return run
        time.sleep(0.1)
    raise AssertionError(f"run did not finish: {run_id}")


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))

    from boss import config
    from boss.board_view import (
        ActionValidationError,
        WebActionManager,
        create_server,
        load_board_data,
    )

    start_script = _load_start_script(here)
    for script_name in (
        "1_generate_stories_and_tasks.py",
        "2_go_to_work.py",
        "start.py",
    ):
        source = (here / script_name).read_text(encoding="utf-8")
        assert "Path(__file__).resolve().parent" not in source

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        db_path = tmp / "board.sqlite"
        _seed_board(db_path)

        page = load_board_data(db_path, page=1, page_size=1)
        assert page["ok"] is True
        assert page["db_exists"] is True
        assert page["summary"]["stories"]["total"] == 2
        assert page["summary"]["tasks"]["total"] == 4
        assert page["total_pages"] == 2
        assert len(page["stories"]) == 1
        assert page["stories"][0]["expected_deliverables"] == "用户完成登录后获得会话令牌。"
        assert page["stories"][0]["tasks"][0]["expected_deliverables"] == "提供 backend login API。"
        assert page["stories"][0]["tasks"][0]["actual_deliverables"] == "已提供 POST /login。"

        found_by_task = load_board_data(db_path, q="backend")
        assert found_by_task["total_filtered_stories"] == 1
        assert found_by_task["stories"][0]["name"] == "邮箱密码登录"
        assert len(found_by_task["stories"][0]["tasks"]) == 1
        assert found_by_task["stories"][0]["tasks"][0]["name"] == "实现登录接口"

        found_by_deliverable = load_board_data(db_path, q="会话令牌")
        assert found_by_deliverable["total_filtered_stories"] == 1
        assert found_by_deliverable["stories"][0]["name"] == "邮箱密码登录"

        found_by_task_deliverable = load_board_data(db_path, q="POST /login")
        assert found_by_task_deliverable["total_filtered_stories"] == 1
        assert found_by_task_deliverable["stories"][0]["tasks"][0]["name"] == "实现登录接口"

        failed = load_board_data(db_path, task_status="failed")
        assert failed["total_filtered_stories"] == 1
        assert failed["stories"][0]["name"] == "只读看板页面"
        assert failed["stories"][0]["visible_task_total"] == 1
        assert failed["stories"][0]["tasks"][0]["status"] == "failed"

        done_stories = load_board_data(db_path, story_status="done")
        assert done_stories["total_filtered_stories"] == 1
        assert done_stories["stories"][0]["status"] == "done"

        missing = tmp / "missing.sqlite"
        missing_payload = load_board_data(missing)
        assert missing_payload["ok"] is True
        assert missing_payload["db_exists"] is False
        assert missing_payload["summary"]["stories"]["total"] == 0
        assert not missing.exists(), "read-only load must not create a missing database"

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            blocked_port = blocker.getsockname()[1]

            fallback_server, fallback_error = start_script.create_server_with_default_fallback(
                db_path,
                host="127.0.0.1",
                port=blocked_port,
                page_size=1,
                allow_fallback=True,
            )
            try:
                assert fallback_error is not None
                assert fallback_server.server_address[1] != blocked_port
            finally:
                fallback_server.server_close()

            try:
                start_script.create_server_with_default_fallback(
                    db_path,
                    host="127.0.0.1",
                    port=blocked_port,
                    page_size=1,
                    allow_fallback=False,
                )
            except OSError:
                pass
            else:
                raise AssertionError("explicit ports should not fall back automatically")

        _write_action_scripts(tmp)
        old_target_root = config.TARGET_ROOT
        old_env_target = os.environ.get("BOSS_TARGET_ROOT")
        try:
            config.TARGET_ROOT = None
            os.environ.pop("BOSS_TARGET_ROOT", None)
            missing_target_manager = WebActionManager(
                project_root=tmp,
                log_dir=tmp / "missing-target-logs",
                actions=_test_actions(),
            )
            try:
                missing_target_manager.start_run(
                    "go-to-work",
                    {"max_task_num": 1, "engineer_num": 1, "agent": "codex"},
                )
            except ActionValidationError as exc:
                assert "未能定位目标项目仓库" in str(exc)
            else:
                raise AssertionError("target-aware actions must reject missing target root")
        finally:
            config.TARGET_ROOT = old_target_root
            if old_env_target is None:
                os.environ.pop("BOSS_TARGET_ROOT", None)
            else:
                os.environ["BOSS_TARGET_ROOT"] = old_env_target

        target_root = tmp / "target-project"
        target_root.mkdir()

        config.set_target_root(target_root)
        action_manager = WebActionManager(
            project_root=tmp,
            log_dir=tmp / "web-action-logs",
            db_path=db_path,
            agent_log_dir=tmp / "agent-logs",
            actions=_test_actions(),
        )
        server = create_server(
            db_path,
            host="127.0.0.1",
            port=0,
            page_size=1,
            action_manager=action_manager,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = server.server_address[:2]
            base = f"http://{host}:{port}"
            index_html = _read_text(base + "/")
            assert "Story / Task 工作台" in index_html
            assert "阅读模式" in index_html
            assert "执行脚本" in index_html
            assert "action-list" in index_html
            assert "edit-dialog" in index_html

            app_css = _read_text(base + "/app.css")
            assert ".workspace-header" in app_css
            assert ".task-card" in app_css
            assert ".action-card" in app_css
            assert ".run-log" in app_css
            assert ".run-output-tabs" in app_css
            assert ".stop-run-button" in app_css
            assert ".auto-scroll-toggle" in app_css
            assert ".deliverable-block" in app_css
            assert ".task-deliverables" in app_css
            assert ".edit-dialog" in app_css
            assert ".edit-button" in app_css

            app_js = _read_text(base + "/app.js")
            assert "expandedStories" in app_js
            assert "defaultExpandedStories" in app_js
            assert "deliverableBlock" in app_js
            assert "Story 交付产物" in app_js
            assert "预期交付产物" in app_js
            assert "实际交付产物" in app_js
            assert "/api/runs" in app_js
            assert "refreshActionState" in app_js
            assert "autoScrollRunLog" in app_js
            assert "scrollRunLogToBottom" in app_js
            assert "runLogScrollPositions" in app_js
            assert "saveRunLogScrollPosition" in app_js
            assert "restoreRunLogScrollPosition" in app_js
            assert "data-log-tab-id" in app_js
            assert "selectedRunLogTabs" in app_js
            assert "log_tabs" in app_js
            assert "/stop" in app_js
            assert "强制停止" in app_js
            assert "openEditDialog" in app_js
            assert "PATCH" in app_js
            assert "actual_deliverables" not in app_js.split("async function saveEdit", 1)[1].split("}", 1)[0]

            from boss.db import Board

            board = Board(db_path)
            try:
                original_story = board.get_story(2)
                original_task = board.get_task(1)
                assert original_story is not None
                assert original_task is not None
            finally:
                board.close()
            time.sleep(1.1)

            story_update_code, story_update_payload = _request_json(
                base + "/api/stories/2",
                method="PATCH",
                payload={
                    "name": "可编辑看板页面",
                    "desc": "页面允许人工修正 story 字段。",
                    "expected_deliverables": "页面保存 story 名称、描述、预期交付产物和状态。",
                    "status": "done",
                },
            )
            assert story_update_code == 200, story_update_payload
            updated_story = story_update_payload["story"]
            assert updated_story["name"] == "可编辑看板页面"
            assert updated_story["desc"] == "页面允许人工修正 story 字段。"
            assert updated_story["expected_deliverables"] == "页面保存 story 名称、描述、预期交付产物和状态。"
            assert updated_story["status"] == "done"
            assert updated_story["updated_time"] != original_story.updated_time

            task_update_code, task_update_payload = _request_json(
                base + "/api/tasks/1",
                method="PATCH",
                payload={
                    "name": "实现登录接口修订",
                    "desc": "人工修正 task 描述。",
                    "expected_deliverables": "登录接口预期交付已修订。",
                    "actual_deliverables": "不应通过编辑接口更新。",
                    "status": "running",
                },
            )
            assert task_update_code == 200, task_update_payload
            updated_task = task_update_payload["task"]
            assert updated_task["name"] == "实现登录接口修订"
            assert updated_task["desc"] == "人工修正 task 描述。"
            assert updated_task["expected_deliverables"] == "登录接口预期交付已修订。"
            assert updated_task["actual_deliverables"] == original_task.actual_deliverables
            assert updated_task["status"] == "running"
            assert updated_task["updated_time"] != original_task.updated_time

            board = Board(db_path)
            try:
                persisted_task = board.get_task(1)
                assert persisted_task is not None
                assert persisted_task.actual_deliverables == original_task.actual_deliverables
                assert persisted_task.expected_deliverables == "登录接口预期交付已修订。"
            finally:
                board.close()

            empty_name_code, empty_name_payload = _request_json(
                base + "/api/stories/1",
                method="PATCH",
                payload={
                    "name": "  ",
                    "desc": "empty names are invalid",
                    "expected_deliverables": "",
                    "status": "pending",
                },
            )
            assert empty_name_code == 400, empty_name_payload
            assert "名称不能为空" in empty_name_payload["error"]

            invalid_status_code, invalid_status_payload = _request_json(
                base + "/api/tasks/1",
                method="PATCH",
                payload={
                    "name": "状态非法",
                    "desc": "",
                    "expected_deliverables": "",
                    "status": "deleted",
                },
            )
            assert invalid_status_code == 400, invalid_status_payload
            assert "状态只能是" in invalid_status_payload["error"]

            missing_story_code, missing_story_payload = _request_json(
                base + "/api/stories/999",
                method="PATCH",
                payload={
                    "name": "missing",
                    "desc": "",
                    "expected_deliverables": "",
                    "status": "pending",
                },
            )
            assert missing_story_code == 404, missing_story_payload

            missing_task_code, missing_task_payload = _request_json(
                base + "/api/tasks/999",
                method="PATCH",
                payload={
                    "name": "missing",
                    "desc": "",
                    "expected_deliverables": "",
                    "status": "pending",
                },
            )
            assert missing_task_code == 404, missing_task_payload

            actions_code, actions_payload = _request_json(base + "/api/actions")
            assert actions_code == 200, actions_payload
            assert actions_payload["ok"] is True
            assert [item["id"] for item in actions_payload["actions"]] == [
                "generate-stories-and-tasks",
                "go-to-work",
            ]
            assert actions_payload["actions"][0]["params"][0]["note"]
            work_param_flags = [
                param["flag"] for param in actions_payload["actions"][1]["params"]
            ]
            assert work_param_flags == [
                "--max-task-num",
                "--engineer-num",
                "--agent",
                "--target-root",
                "--retry-failed",
            ], work_param_flags
            work_target_param = actions_payload["actions"][1]["params"][3]
            assert work_target_param["type"] == "path"
            assert work_target_param["default"] == str(target_root), work_target_param

            start_code, start_payload = _request_json(
                base + "/api/runs",
                method="POST",
                payload={
                    "action_id": "generate-stories-and-tasks",
                    "params": {
                        "engineer_num": 2,
                        "agent": "codex",
                        "reset_board": True,
                    },
                },
            )
            assert start_code == 201, start_payload
            run = start_payload["run"]
            assert run["status"] in {"starting", "running"}, run
            assert "--engineer-num 2" in run["command"], run["command"]
            assert "--reset-board" in run["command"], run["command"]
            assert "--target-root" in run["command"], run["command"]
            assert run["params"]["target_root"] == str(target_root), run["params"]

            conflict_code, conflict_payload = _request_json(
                base + "/api/runs",
                method="POST",
                payload={
                    "action_id": "go-to-work",
                    "params": {
                        "max_task_num": 1,
                        "engineer_num": 1,
                        "agent": "codex",
                    },
                },
            )
            assert conflict_code == 409, conflict_payload
            assert conflict_payload["active_run"]["id"] == run["id"]

            finished = _wait_for_run(base, run["id"])
            assert finished["status"] == "succeeded", finished
            assert finished["return_code"] == 0, finished
            assert "split agent=codex engineer=2 reset=True" in finished["log"]
            assert f"target={target_root}" in finished["log"]
            assert f"env={target_root}" in finished["log"]
            assert Path(finished["log_path"]).exists()

            alternate_target = tmp / "alternate-target"
            alternate_target.mkdir()
            work_start_code, work_start_payload = _request_json(
                base + "/api/runs",
                method="POST",
                payload={
                    "action_id": "go-to-work",
                    "params": {
                        "max_task_num": 3,
                        "engineer_num": 2,
                        "agent": "claude",
                        "target_root": str(alternate_target),
                        "retry_failed": True,
                    },
                },
            )
            assert work_start_code == 201, work_start_payload
            work_run = work_start_payload["run"]
            assert "--max-task-num 3" in work_run["command"], work_run["command"]
            assert "--engineer-num 2" in work_run["command"], work_run["command"]
            assert "--agent claude" in work_run["command"], work_run["command"]
            assert "--target-root" in work_run["command"], work_run["command"]
            assert "--retry-failed" in work_run["command"], work_run["command"]
            assert work_run["params"]["target_root"] == str(alternate_target), work_run["params"]
            work_finished = _wait_for_run(base, work_run["id"])
            assert work_finished["status"] == "succeeded", work_finished
            assert "work agent=claude max=3 engineer=2 retry=True" in work_finished["log"]
            assert f"target={alternate_target}" in work_finished["log"]
            assert f"env={alternate_target}" in work_finished["log"]
            log_tabs = work_finished["log_tabs"]
            assert log_tabs[0]["title"] == "主循环输出", log_tabs
            assert "work agent=claude" in log_tabs[0]["log"], log_tabs[0]
            agent_tabs = [tab for tab in log_tabs if tab["kind"] == "agent"]
            assert len(agent_tabs) == 1, agent_tabs
            assert agent_tabs[0]["title"] == "实现只读 Web 页面", agent_tabs[0]
            assert agent_tabs[0]["purpose"] == "dev-task-3", agent_tabs[0]
            assert "agent detail line" in agent_tabs[0]["log"], agent_tabs[0]

            imported_log_dir = tmp / "imported-web-action-logs"
            imported_log_dir.mkdir()
            imported_run_id = "1777319999999-abcd"
            imported_web_log = imported_log_dir / f"{imported_run_id}-go-to-work.log"
            imported_web_log.write_text(
                "\n".join(
                    [
                        f"# run_id: {imported_run_id}",
                        "# action: 步骤2：并行开发",
                        "# script: fake_work.py",
                        f"# cwd: {tmp}",
                        "# command: fake_work.py --max-task-num 3",
                        "# started_time: 2026-04-27T17:07:37+00:00",
                        "",
                        "===== OUTPUT =====",
                        f"[stderr] [codex] running (dev-task-3) live_log={agent_tabs[0]['path']}",
                        f"[stderr] [codex] still running (dev-task-3) live_log={agent_tabs[0]['path']}",
                    ]
                ),
                encoding="utf-8",
            )
            restarted_manager = WebActionManager(
                project_root=tmp,
                log_dir=imported_log_dir,
                db_path=db_path,
                agent_log_dir=tmp / "agent-logs",
                actions=_test_actions(),
            )
            imported_payload = restarted_manager.actions_payload()
            assert imported_payload["active_run_id"] == imported_run_id, imported_payload
            imported_run = imported_payload["active_run"]
            assert imported_run["status"] == "running", imported_run
            imported_agent_tabs = [tab for tab in imported_run["log_tabs"] if tab["kind"] == "agent"]
            assert len(imported_agent_tabs) == 1, imported_agent_tabs
            assert imported_agent_tabs[0]["title"] == "实现只读 Web 页面", imported_agent_tabs[0]

            invalid_action_code, invalid_action_payload = _request_json(
                base + "/api/runs",
                method="POST",
                payload={"action_id": "missing", "params": {}},
            )
            assert invalid_action_code == 400, invalid_action_payload

            invalid_num_code, invalid_num_payload = _request_json(
                base + "/api/runs",
                method="POST",
                payload={
                    "action_id": "go-to-work",
                    "params": {
                        "max_task_num": 0,
                        "engineer_num": 1,
                        "agent": "codex",
                    },
                },
            )
            assert invalid_num_code == 400, invalid_num_payload

            invalid_agent_code, invalid_agent_payload = _request_json(
                base + "/api/runs",
                method="POST",
                payload={
                    "action_id": "go-to-work",
                    "params": {
                        "max_task_num": 1,
                        "engineer_num": 1,
                        "agent": "bad-agent",
                    },
                },
            )
            assert invalid_agent_code == 400, invalid_agent_payload

            api_url = base + "/api/board?" + urllib.parse.urlencode({"page": 2})
            http_page = _read_json(api_url)
            assert http_page["page"] == 2
            assert http_page["page_size"] == 1

            req = urllib.request.Request(base + "/api/board", method="POST")
            try:
                urllib.request.urlopen(req, timeout=5)
            except urllib.error.HTTPError as exc:
                assert exc.code == 405
                assert exc.headers.get("Allow") == "GET, HEAD"
            else:
                raise AssertionError("POST should be rejected for the read-only board")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        stop_manager = WebActionManager(
            project_root=tmp,
            log_dir=tmp / "stop-action-logs",
            db_path=db_path,
            actions=_stop_test_actions(),
        )
        stop_server = create_server(
            db_path,
            host="127.0.0.1",
            port=0,
            page_size=1,
            action_manager=stop_manager,
        )
        stop_thread = threading.Thread(target=stop_server.serve_forever, daemon=True)
        stop_thread.start()
        try:
            host, port = stop_server.server_address[:2]
            stop_base = f"http://{host}:{port}"

            missing_stop_code, missing_stop_payload = _request_json(
                stop_base + "/api/runs/missing/stop",
                method="POST",
            )
            assert missing_stop_code == 404, missing_stop_payload

            hang_start_code, hang_start_payload = _request_json(
                stop_base + "/api/runs",
                method="POST",
                payload={"action_id": "go-to-work", "params": {}},
            )
            assert hang_start_code == 201, hang_start_payload
            hang_run = hang_start_payload["run"]
            assert hang_run["status"] in {"starting", "running"}, hang_run
            assert hang_run["pid"] is not None, hang_run

            from boss.db import Board

            board = Board(db_path)
            try:
                board.update_task_status(
                    3,
                    config.TaskStatus.RUNNING.value,
                    operator=f"{socket.gethostname()}:{hang_run['pid']}:task-3",
                )
            finally:
                board.close()

            encoded_hang_id = urllib.parse.quote(hang_run["id"])
            stop_code, stop_payload = _request_json(
                stop_base + f"/api/runs/{encoded_hang_id}/stop",
                method="POST",
            )
            assert stop_code == 200, stop_payload
            assert stop_payload["run"]["status"] in {"stopping", "stopped"}, stop_payload

            stopped = _wait_for_run(stop_base, hang_run["id"])
            assert stopped["status"] == "stopped", stopped
            assert stopped["error"] == "用户强制停止", stopped
            assert "stopped_by_user: true" in stopped["log"], stopped["log"]
            assert "failed_running_tasks: 1" in stopped["log"], stopped["log"]

            repeat_stop_code, repeat_stop_payload = _request_json(
                stop_base + f"/api/runs/{encoded_hang_id}/stop",
                method="POST",
            )
            assert repeat_stop_code == 200, repeat_stop_payload
            assert repeat_stop_payload["run"]["status"] == "stopped", repeat_stop_payload

            orphan = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import time; time.sleep(30)",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            sibling = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import time; time.sleep(30)",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                orphan_run_id = "1777320000000-orph"
                orphan_log_dir = tmp / "orphan-web-action-logs"
                orphan_log_dir.mkdir()
                orphan_agent_dir = tmp / "orphan-agent-logs"
                orphan_agent_dir.mkdir()
                orphan_agent_log = orphan_agent_dir / "fake-codex-dev-task-9.log"
                orphan_agent_log.write_text(
                    "\n".join(
                        [
                            "# agent: codex",
                            "# purpose: dev-task-9",
                            f"# pid: {orphan.pid}",
                            f"# child_pid: {orphan.pid}",
                            "# return_code: running",
                            "",
                            "===== LIVE OUTPUT =====",
                        ]
                    ),
                    encoding="utf-8",
                )
                sibling_agent_log = orphan_agent_dir / "fake-codex-dev-task-10.log"
                sibling_agent_log.write_text(
                    "\n".join(
                        [
                            "# agent: codex",
                            "# purpose: dev-task-10",
                            f"# pid: {orphan.pid}",
                            f"# child_pid: {sibling.pid}",
                            "# return_code: running",
                            "",
                            "===== LIVE OUTPUT =====",
                        ]
                    ),
                    encoding="utf-8",
                )
                orphan_log = orphan_log_dir / f"{orphan_run_id}-go-to-work.log"
                orphan_log.write_text(
                    f"# run_id: {orphan_run_id}\n"
                    "# action: 步骤2：并行开发\n"
                    "# script: fake_hang.py\n"
                    f"# cwd: {tmp}\n"
                    "# command: fake_hang.py\n"
                    "# started_time: 2026-04-27T17:07:37+00:00\n\n"
                    "===== OUTPUT =====\n"
                    f"[stderr] [codex] running (dev-task-9) pid=999 live_log={orphan_agent_log}\n",
                    encoding="utf-8",
                )
                orphan_manager = WebActionManager(
                    project_root=tmp,
                    log_dir=orphan_log_dir,
                    db_path=db_path,
                    agent_log_dir=orphan_agent_dir,
                    actions=_stop_test_actions(),
                )
                stopped_orphan = orphan_manager.stop_run(orphan_run_id)
                assert stopped_orphan is not None
                assert stopped_orphan["status"] == "stopped", stopped_orphan
                assert "stopped_by_user: true" in stopped_orphan["log"], stopped_orphan["log"]
                for _ in range(30):
                    if orphan.poll() is not None and sibling.poll() is not None:
                        break
                    time.sleep(0.1)
                assert orphan.poll() is not None, "log-derived pid was not terminated"
                assert sibling.poll() is not None, "sibling agent pid was not terminated"
            finally:
                if orphan.poll() is None:
                    orphan.kill()
                    orphan.wait(timeout=5)
                if sibling.poll() is None:
                    sibling.kill()
                    sibling.wait(timeout=5)

            stop_actions_code, stop_actions_payload = _request_json(stop_base + "/api/actions")
            assert stop_actions_code == 200, stop_actions_payload
            assert stop_actions_payload["active_run_id"] is None, stop_actions_payload

            board = Board(db_path)
            try:
                stopped_task = board.get_task(3)
                assert stopped_task is not None
                assert stopped_task.status == config.TaskStatus.FAILED.value, stopped_task
            finally:
                board.close()

            quick_start_code, quick_start_payload = _request_json(
                stop_base + "/api/runs",
                method="POST",
                payload={"action_id": "quick-run", "params": {}},
            )
            assert quick_start_code == 201, quick_start_payload
            quick_finished = _wait_for_run(stop_base, quick_start_payload["run"]["id"])
            assert quick_finished["status"] == "succeeded", quick_finished
            assert "quick done" in quick_finished["log"], quick_finished["log"]
        finally:
            stop_server.shutdown()
            stop_server.server_close()
            stop_thread.join(timeout=5)

    print("[board-view] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
