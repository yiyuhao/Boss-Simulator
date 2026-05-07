#!/usr/bin/env python3
"""Regression check for live AI subprocess logs."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import List


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))

    from boss import config
    from boss.ai_agent import BaseAgent

    class EchoAgent(BaseAgent):
        name = "echo"

        def _structured_cmd(self, prompt: str, cwd: Path, purpose: str) -> List[str]:
            return []

        def _dev_cmd(self, prompt: str, cwd: Path) -> List[str]:
            return []

        def _stdin_for_run(self, prompt: str) -> str:
            return prompt

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        config.BOSS_RUNTIME_DIR = tmp / ".boss"
        config.LOGS_DIR = config.BOSS_RUNTIME_DIR / "logs"
        config.WORKTREES_DIR = config.BOSS_RUNTIME_DIR / "worktrees"
        config.RUNS_DIR = config.BOSS_RUNTIME_DIR / "runs"

        cmd = [
            sys.executable,
            "-c",
            (
                "import sys; "
                "data=sys.stdin.read().strip(); "
                "print('OUT:' + data); "
                "print('ERR:ok', file=sys.stderr)"
            ),
        ]
        proc = EchoAgent()._run(cmd, "hello", "live-log-test", tmp)
        assert proc.returncode == 0, proc
        assert "OUT:hello" in proc.stdout, proc.stdout
        assert "ERR:ok" in proc.stderr, proc.stderr

        logs = list(config.LOGS_DIR.glob("*-echo-live-log-test.log"))
        assert len(logs) == 1, logs
        text = logs[0].read_text(encoding="utf-8")
        assert "===== LIVE OUTPUT =====" in text
        assert "[stdout] OUT:hello" in text
        assert "[stderr] ERR:ok" in text
        assert "===== RESULT =====" in text
        assert "return_code: 0" in text

    print("[live-log] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
