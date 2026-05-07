"""加载必要知识库：递归扫描 docs/** 下的文本文件并渲染为 @path 引用。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from . import config


# 常见文本文件扩展名白名单（小写）
_TEXT_EXTS = {
    ".md", ".markdown", ".txt", ".rst", ".adoc",
    ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".csv", ".tsv",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".java", ".kt", ".rs",
    ".c", ".h", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".m",
    ".sh", ".bash", ".zsh", ".fish", ".ps1",
    ".sql", ".html", ".htm", ".xml", ".css", ".scss", ".less",
    ".dockerfile", ".env",
}

_RULE_FILE_NAMES = {
    "agents.md",
    "claude.md",
    "instructions.md",
    "rules.md",
}


@dataclass
class KnowledgeFile:
    relpath: str

    @property
    def path(self) -> Path:
        return config.CONTROL_ROOT / self.relpath


def _is_text_file(path: Path, max_probe_bytes: int = 4096) -> bool:
    if path.suffix.lower() in _TEXT_EXTS:
        return True
    if path.name.lower() in {"dockerfile", "makefile", "readme", "license"}:
        return True
    try:
        with path.open("rb") as f:
            chunk = f.read(max_probe_bytes)
        if b"\x00" in chunk:
            return False
        try:
            chunk.decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False
    except OSError:
        return False


def _read_dir(base: Path) -> List[KnowledgeFile]:
    if not base.exists():
        return []
    out: List[KnowledgeFile] = []
    for p in sorted(base.rglob("*")):
        if not p.is_file():
            continue
        if p.name.startswith(".gitkeep") or p.name.startswith("."):
            continue
        if not _is_text_file(p):
            continue
        rel = p.relative_to(config.CONTROL_ROOT).as_posix()
        out.append(KnowledgeFile(relpath=rel))
    return out


def _is_project_rule_file(kf: KnowledgeFile) -> bool:
    name = Path(kf.relpath).name.casefold()
    return name in _RULE_FILE_NAMES or name.endswith(".rules.md")


def load_knowledge_files() -> List[KnowledgeFile]:
    """加载全部必要知识库文件。

    按需求文档：requirement_knowledges/neccesary、requirement_knowledges/doing、
    tech_knowledges/neccesary 都属于"每次任务执行都必要完整查阅的"知识。
    """
    files: List[KnowledgeFile] = []
    files.extend(_read_dir(config.REQ_NECCESARY_DIR))
    files.extend(_read_dir(config.REQ_DOING_DIR))
    files.extend(_read_dir(config.TECH_NECCESARY_DIR))
    return files


def load_project_rule_files() -> List[KnowledgeFile]:
    """加载项目强制规则文件。

    boss-simulator 不理解具体项目技术栈，只按通用命名约定识别规则文件。
    """
    return [kf for kf in _read_dir(config.TECH_NECCESARY_DIR) if _is_project_rule_file(kf)]


def load_doing_files() -> List[KnowledgeFile]:
    """加载本轮待拆需求文件。"""
    return _read_dir(config.REQ_DOING_DIR)


def load_background_knowledge_files() -> List[KnowledgeFile]:
    """加载拆 story 时只作为背景参考的知识文件。"""
    files: List[KnowledgeFile] = []
    files.extend(_read_dir(config.REQ_NECCESARY_DIR))
    files.extend(_read_dir(config.TECH_NECCESARY_DIR))
    return files


def _render_agent_path(path: Path, cwd: Path) -> str:
    """把真实文件路径渲染为 agent 可读的 @path 引用路径。"""
    abs_path = path.absolute()
    abs_cwd = cwd.absolute()
    try:
        rendered = os.path.relpath(str(abs_path), start=str(abs_cwd))
    except ValueError:
        # Windows 不同盘符时无法计算相对路径，退回绝对路径。
        rendered = str(abs_path)
    return rendered.replace("\\", "/")


def render_knowledge(
    files: Optional[List[KnowledgeFile]] = None,
    cwd: Optional[Path] = None,
    *,
    exclude_project_rules: bool = False,
) -> str:
    """把知识库文件渲染为给 agent 的 @path 引用列表，不拼接文件正文。"""
    if files is None:
        files = load_knowledge_files()
    if exclude_project_rules:
        files = [kf for kf in files if not _is_project_rule_file(kf)]
    if not files:
        return "(知识库为空)"
    base_cwd = cwd or config.CONTROL_ROOT
    refs: List[str] = []
    for kf in files:
        refs.append(f"@{_render_agent_path(kf.path, base_cwd)}")
    return "\n".join(refs)


def render_project_rules(files: Optional[List[KnowledgeFile]] = None) -> str:
    """把项目规则文件内联到 prompt，使规则比普通知识引用更明确。"""
    if files is None:
        files = load_project_rule_files()
    if not files:
        return "(无项目强制执行规则)"

    chunks: List[str] = []
    for kf in files:
        try:
            content = kf.path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError as exc:
            content = f"(无法读取规则文件: {exc})"
        if not content:
            content = "(空规则文件)"
        chunks.append(f"## @{kf.relpath}\n\n{content}")
    return "\n\n".join(chunks)


def doing_is_empty() -> bool:
    """检查 docs/requirement_knowledges/doing 目录是否为空（无任何文本文件）。"""
    files = load_doing_files()
    return len(files) == 0
