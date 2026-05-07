#!/usr/bin/env python3
"""Regression checks for generic project rule rendering."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(here))

    from boss import config, knowledge

    with tempfile.TemporaryDirectory() as td:
        control = Path(td) / "boss-simulator"
        config.CONTROL_ROOT = control
        config.PROJECT_ROOT = control
        config.DOCS_DIR = control / "docs"
        config.REQ_NECCESARY_DIR = (
            config.DOCS_DIR / "requirement_knowledges" / "neccesary"
        )
        config.REQ_DOING_DIR = (
            config.DOCS_DIR / "requirement_knowledges" / "doing"
        )
        config.TECH_NECCESARY_DIR = (
            config.DOCS_DIR / "tech_knowledges" / "neccesary"
        )
        config.ARCHIVED_DIR = config.DOCS_DIR / "archived_files"

        config.ensure_docs_dirs()
        (config.REQ_DOING_DIR / "feature.md").write_text(
            "feature knowledge\n",
            encoding="utf-8",
        )
        (config.TECH_NECCESARY_DIR / "RULES.md").write_text(
            "必须使用项目指定流程。\n",
            encoding="utf-8",
        )
        (config.TECH_NECCESARY_DIR / "review.rules.md").write_text(
            "不得改用未允许的替代方案。\n",
            encoding="utf-8",
        )
        (config.TECH_NECCESARY_DIR / "architecture.md").write_text(
            "ordinary architecture note\n",
            encoding="utf-8",
        )

        project_rules = knowledge.render_project_rules()
        assert "@docs/tech_knowledges/neccesary/RULES.md" in project_rules
        assert "@docs/tech_knowledges/neccesary/review.rules.md" in project_rules
        assert "必须使用项目指定流程" in project_rules
        assert "不得改用未允许的替代方案" in project_rules
        assert "ordinary architecture note" not in project_rules

        refs_without_rules = knowledge.render_knowledge(
            cwd=control,
            exclude_project_rules=True,
        )
        assert "@docs/requirement_knowledges/doing/feature.md" in refs_without_rules
        assert "@docs/tech_knowledges/neccesary/architecture.md" in refs_without_rules
        assert "RULES.md" not in refs_without_rules
        assert "review.rules.md" not in refs_without_rules

        all_refs = knowledge.render_knowledge(cwd=control)
        assert "@docs/tech_knowledges/neccesary/RULES.md" in all_refs
        assert "@docs/tech_knowledges/neccesary/review.rules.md" in all_refs

    print("[knowledge-rules] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
