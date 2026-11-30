# -*- coding: utf-8 -*-
"""技能加载器。

读取 `skills/<name>/SKILL.md` 的 YAML frontmatter 与正文，按阶段注入到
LLM 调用的 system prompt。没有技能目录时返回空上下文，不阻塞任何阶段。
"""

from __future__ import annotations

import functools
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

import yaml

SKILLS_ENV = "SCIENTIST_SKILLS"
STAGE_SKILLS = {
    "LIT": "literature-review",
    "PLAN": "experiment-design",
    "EXP": "experiment-execution",
    "DIAG": "error-analysis",
    "WRITE": "paper-writing",
    "EVOLVE": "self-iteration",
    "MEM": "memory-curation",
}


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str
    path: Path

    def digest(self, max_chars: int = 2500) -> str:
        return self.body[:max_chars].strip()


def skills_dir() -> Optional[Path]:
    candidates = []
    override = os.environ.get(SKILLS_ENV)
    if override:
        candidates.append(Path(override))
    candidates.append(Path(__file__).resolve().parents[3] / "skills")
    candidates.append(Path(__file__).resolve().parents[1] / "skills")
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


@functools.lru_cache(maxsize=None)
def load_skill(name: str) -> Optional[Skill]:
    root = skills_dir()
    if root is None:
        return None
    path = root / name / "SKILL.md"
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    meta, body = _parse(text)
    return Skill(
        name=str(meta.get("name") or name),
        description=str(meta.get("description") or "").strip(),
        body=body,
        path=path,
    )


def skill_for_stage(stage: str) -> Optional[Skill]:
    name = STAGE_SKILLS.get(stage.upper())
    return load_skill(name) if name else None


def skill_context(stage: str, max_chars: int = 2500) -> str:
    skill = skill_for_stage(stage)
    if skill is None or not skill.body:
        return ""
    return (
        f"\n\n## Loaded skill: {skill.name}\n"
        f"{skill.description}\n\n{skill.digest(max_chars)}"
    )


def list_skills() -> List[Skill]:
    root = skills_dir()
    if root is None:
        return []
    result = []
    for path in sorted(root.iterdir()):
        skill = load_skill(path.name) if (path / "SKILL.md").is_file() else None
        if skill is not None:
            result.append(skill)
    return result


def _parse(text: str) -> tuple[Dict[str, object], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text.strip()
    end = None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            end = index
            break
    if end is None:
        return {}, text.strip()
    try:
        meta = yaml.safe_load("\n".join(lines[1:end])) or {}
    except yaml.YAMLError:
        meta = {}
    body = "\n".join(lines[end + 1 :]).strip()
    return (meta if isinstance(meta, dict) else {}), body
