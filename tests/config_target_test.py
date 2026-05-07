#!/usr/bin/env python3
"""Regression checks for target repository discovery."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))

    from boss import config

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        explicit = tmp / "explicit-project"
        explicit.mkdir()
        root, source, error = config._discover_target_root(  # type: ignore[attr-defined]
            tmp / "standalone" / "boss-simulator",
            {"BOSS_TARGET_ROOT": str(explicit)},
        )
        assert root == explicit
        assert source == "BOSS_TARGET_ROOT"
        assert error is None
        configured = config.set_target_root(explicit, update_env=False)
        assert configured == explicit
        assert config.TARGET_RUNTIME_DIR == explicit / ".boss"
        assert config.WORKTREES_DIR == explicit / ".boss" / "worktrees"

        parent_repo = tmp / "parent-project"
        parent_repo.mkdir()
        (parent_repo / ".git").mkdir()
        control_in_parent = parent_repo / "boss-simulator"
        control_in_parent.mkdir()
        root, source, error = config._discover_target_root(  # type: ignore[attr-defined]
            control_in_parent,
            {},
        )
        assert root == parent_repo
        assert source == "parent-git"
        assert error is None

        workspace = tmp / "workspace"
        workspace.mkdir()
        standalone = workspace / "boss-simulator"
        standalone.mkdir()
        target = workspace / "target-project"
        target.mkdir()
        (target / ".git").mkdir()
        embedded = target / "boss-simulator"
        embedded.mkdir()

        original_path_key = config._path_key  # type: ignore[attr-defined]

        def fake_path_key(path: Path) -> str:
            if path == embedded:
                return original_path_key(standalone)
            return original_path_key(path)

        config._path_key = fake_path_key  # type: ignore[attr-defined]
        try:
            root, source, error = config._discover_target_root(standalone, {})  # type: ignore[attr-defined]
            assert root == target
            assert source == "linked-sibling"
            assert error is None

            second_target = workspace / "second-target"
            second_target.mkdir()
            (second_target / ".git").mkdir()
            second_embedded = second_target / "boss-simulator"
            second_embedded.mkdir()

            def fake_ambiguous_path_key(path: Path) -> str:
                if path in {embedded, second_embedded}:
                    return original_path_key(standalone)
                return original_path_key(path)

            config._path_key = fake_ambiguous_path_key  # type: ignore[attr-defined]
            root, source, error = config._discover_target_root(standalone, {})  # type: ignore[attr-defined]
            assert root is None
            assert source is None
            assert error is not None and "多个链接" in error
        finally:
            config._path_key = original_path_key  # type: ignore[attr-defined]

    print("[config-target] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
