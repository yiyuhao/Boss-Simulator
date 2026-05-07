#!/usr/bin/env python3
"""Regression checks for Windows-safe agent binary resolution."""

from __future__ import annotations

import sys
from pathlib import Path


def touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return path


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))
    tmp_root = here / ".boss" / "testdata" / "agent_binary_resolver"
    tmp_root.mkdir(parents=True, exist_ok=True)

    from boss.ai_agent import AgentError, _resolve_agent_binary

    case1 = tmp_root / "case1"
    npm_dir = case1 / "npm"
    codex_shell = touch(npm_dir / "codex")
    codex_cmd = touch(npm_dir / "codex.cmd")
    codex_ps1 = touch(npm_dir / "codex.ps1")

    def fake_which(name: str) -> str | None:
        return {
            "codex": str(codex_shell),
            "codex.cmd": str(codex_cmd),
            "codex.ps1": str(codex_ps1),
        }.get(name)

    resolved = _resolve_agent_binary(
        "codex",
        "BOSS_CODEX_BIN",
        "Codex CLI",
        env={},
        which=fake_which,
        is_windows=True,
    )
    assert resolved == str(codex_cmd), resolved

    case2 = tmp_root / "case2"
    override = touch(case2 / "custom-codex.cmd")
    fallback = touch(case2 / "codex.cmd")

    resolved = _resolve_agent_binary(
        "codex",
        "BOSS_CODEX_BIN",
        "Codex CLI",
        env={"BOSS_CODEX_BIN": str(override)},
        which=lambda name: str(fallback),
        is_windows=True,
    )
    assert resolved == str(override), resolved

    case3 = tmp_root / "case3"
    codex_ps1 = touch(case3 / "codex.ps1")

    try:
        _resolve_agent_binary(
            "codex",
            "BOSS_CODEX_BIN",
            "Codex CLI",
            env={},
            which=lambda name: str(codex_ps1) if name == "codex.ps1" else None,
            is_windows=True,
        )
    except AgentError as e:
        msg = str(e)
        assert "codex.ps1" in msg, msg
        assert "BOSS_CODEX_BIN" in msg, msg
        assert ".cmd" in msg, msg
    else:
        raise AssertionError("expected AgentError when only codex.ps1 is found")

    print("[agent-binary-resolver] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
