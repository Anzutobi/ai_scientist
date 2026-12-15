# -*- coding: utf-8 -*-
"""技能加载器。

读取 `skills/<name>/SKILL.md` 的 YAML frontmatter 与正文，按阶段、任务领域和
用途动态注入到 LLM 的 system prompt。Skill 只提供方法与判断知识，不执行命令，
也不替代 Schema、Protocol Compiler、Claim Registry 或 Supervisor。

保留早期按阶段单一 Skill 的接口（`load_skill` / `skill_for_stage` /
`skill_context`），新增轻量的多 Skill 选择 `resolve_skills()` /
`skill_context_for()`。选择只用元数据匹配，不调用额外 LLM。
"""

from __future__ import annotations

import functools
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional

import yaml

SKILLS_ENV = "SCIENTIST_SKILLS"
DEFAULT_SKILL_BUDGET = 12000
STAGE_SKILLS = {
    "LIT": "literature-review",
    "PLAN": "experiment-design",
    "EXP": "experiment-execution",
    "DIAG": "error-analysis",
    "WRITE": "paper-writing",
    "EVOLVE": "self-iteration",
    "MEM": "memory-curation",
}
# 只用于匹配，不建立能力注册中心；中文别名覆盖常见研究领域输入。
DOMAIN_ALIASES = {
    "machine learning": "machine-learning",
    "machine-learning": "machine-learning",
    "ml": "machine-learning",
    "机器学习": "machine-learning",
    "computer science": "computer-science",
    "computer-science": "computer-science",
    "cs": "computer-science",
    "计算机": "computer-science",
    "计算机科学": "computer-science",
    "bioinformatics": "bioinformatics",
    "生物信息学": "bioinformatics",
}
SECTION_PRIORITY = ("反模式", "审查", "门禁", "检查", "对照", "指标", "统计", "数据",
                    "输出", "交接", "步骤", "流程", "可行性", "预算")


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str
    path: Path
    stages: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    triggers: tuple[str, ...] = ()
    purposes: tuple[str, ...] = ()

    def digest(self, max_chars: int = 2500) -> str:
        """兼容旧调用；超预算时按整章取舍，不直接截掉后半部分。"""
        return fit_body(self.body, max_chars)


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
        stages=_as_tuple(meta.get("stages")),
        domains=_as_tuple(meta.get("domains")),
        triggers=_as_tuple(meta.get("triggers")),
        purposes=_as_tuple(meta.get("purposes")),
    )


def skill_for_stage(stage: str) -> Optional[Skill]:
    """兼容旧接口：按阶段默认映射只取一个 Skill。"""
    name = STAGE_SKILLS.get(stage.upper())
    return load_skill(name) if name else None


def skill_context(stage: str, max_chars: int = 2500) -> str:
    """兼容旧接口：阶段默认 Skill 的上下文。"""
    skill = skill_for_stage(stage)
    if skill is None or not skill.body:
        return ""
    return render_skill(skill, max_chars)


def resolve_skills(stage: str, brief: object = None, purpose: object = None, *,
                   max_chars: int = DEFAULT_SKILL_BUDGET) -> List[Skill]:
    """选择当前阶段适用的 Skill 列表。

    规则：
    - 通用 Skill（未声明 domains）按阶段/用途加载；
    - 声明了 domains 的领域 Skill 只有在任务 domain 匹配时才加载，避免把
      不相关领域的方法指导注入当前研究；
    - triggers 用于同领域内的排序辅助，不覆盖领域边界；
    - 总字符预算不足时按优先级保留，后加载的 Skill 可能被预算裁掉。
    """
    stage_name = str(stage or "").upper()
    purposes = _purpose_set(purpose)
    domain = _domain_key(_brief_domain(brief))
    text = _brief_text(brief)
    candidates: List[tuple[int, str, Skill]] = []
    for skill in list_skills():
        if not _stage_matches(skill, stage_name):
            continue
        if not _purpose_matches(skill, purposes):
            continue
        if skill.domains:
            if not domain or domain not in {_domain_key(item) for item in skill.domains}:
                continue
        priority = 0 if skill.name == STAGE_SKILLS.get(stage_name) else (1 if not skill.domains else 2)
        # 同领域有触发词时优先，但只影响排序，不排除通用 Skill。
        if skill.triggers and any(str(trigger).casefold() in text for trigger in skill.triggers):
            priority -= 0.5
        candidates.append((priority, skill.name, skill))
    candidates.sort(key=lambda item: (item[0], item[1]))
    selected: List[Skill] = []
    remaining = max(0, int(max_chars))
    for _, _, skill in candidates:
        header = render_header(skill)
        if remaining <= len(header):
            break
        body = fit_body(skill.body, remaining - len(header))
        if not body:
            break
        selected.append(skill)
        remaining -= len(header) + len(body)
    return selected


def skill_context_for(stage: str, brief: object = None, purpose: object = None, *,
                      max_chars: int = DEFAULT_SKILL_BUDGET) -> str:
    """按阶段、领域与用途构造可直接拼入 system prompt 的多 Skill 上下文。"""
    blocks = []
    remaining = max(0, int(max_chars))
    for skill in resolve_skills(stage, brief, purpose, max_chars=max_chars):
        header = render_header(skill)
        if remaining <= len(header):
            break
        body = fit_body(skill.body, remaining - len(header))
        if not body:
            break
        blocks.append(header + body)
        remaining -= len(header) + len(body)
    return "".join(blocks)


def render_header(skill: Skill) -> str:
    """统一的 Skill 标题块，方便测试与日志定位加载了哪些知识。"""
    return f"\n\n## Loaded skill: {skill.name}\n{skill.description}\n\n"


def render_skill(skill: Skill, max_chars: int) -> str:
    header = render_header(skill)
    body = fit_body(skill.body, max(0, int(max_chars) - len(header)))
    return header + body if body else ""


def fit_body(body: str, max_chars: int) -> str:
    """按整章预算正文；超出时保留优先章节并明确列出省略章节。

    不能只保留前 N 个字符：实验设计 Skill 的反模式、审查清单和交接常在后半段，
    简单截断会让模型丢失最重要的约束。
    """
    text = str(body or "").strip()
    if max_chars <= 0 or not text:
        return ""
    if len(text) <= max_chars:
        return text
    sections = _sections(text)
    priority = [index for index, (heading, _) in enumerate(sections)
                if index == 0 or any(key in heading for key in SECTION_PRIORITY)]
    chosen = set()
    used = 0
    reserve = 120  # 为省略说明留出空间
    for index in priority:
        heading, content = sections[index]
        block = (heading + "\n" + content).strip() if heading else content
        if used + len(block) + 2 <= max_chars - reserve:
            chosen.add(index)
            used += len(block) + 2
    for index, (heading, content) in enumerate(sections):
        if index in chosen:
            continue
        block = (heading + "\n" + content).strip() if heading else content
        if used + len(block) + 2 <= max_chars - reserve:
            chosen.add(index)
            used += len(block) + 2
    omitted = [heading for index, (heading, _) in enumerate(sections)
               if index not in chosen and heading]
    parts = []
    for index in sorted(chosen):
        heading, content = sections[index]
        parts.append((heading + "\n" + content).strip() if heading else content)
    result = "\n\n".join(parts)
    if omitted:
        note = "\n\n（超出字符预算，已省略章节：" + "、".join(omitted) + "）"
        result += note
    if len(result) > max_chars:
        result = result[:max(0, max_chars - 1)] + "…"
    return result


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


def _sections(text: str) -> List[tuple[str, str]]:
    """按二级标题切分，保留开头的概览段落。"""
    lines = text.splitlines()
    sections: List[tuple[str, str]] = []
    heading = ""
    buffer: List[str] = []
    for line in lines:
        if line.startswith("## "):
            if buffer or heading:
                sections.append((heading, "\n".join(buffer).strip()))
            heading = line[3:].strip()
            buffer = []
        else:
            buffer.append(line)
    if buffer or heading:
        sections.append((heading, "\n".join(buffer).strip()))
    return [(f"## {heading}", content) if heading else ("", content) for heading, content in sections]


def _as_tuple(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item).strip() for item in value if str(item).strip())


def _purpose_set(value: object) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, str):
        return {value.casefold()}
    return {str(item).casefold() for item in value if str(item).strip()}


def _purpose_matches(skill: Skill, purposes: set[str]) -> bool:
    if not purposes:
        return True
    if not skill.purposes:
        return True
    return bool({item.casefold() for item in skill.purposes} & purposes)


def _stage_matches(skill: Skill, stage: str) -> bool:
    if skill.stages:
        return stage in {str(item).upper() for item in skill.stages}
    return STAGE_SKILLS.get(stage) == skill.name


def _domain_key(value: object) -> str:
    text = str(value or "").strip().casefold().replace("_", "-")
    if not text:
        return ""
    if text in DOMAIN_ALIASES:
        return DOMAIN_ALIASES[text]
    squashed = text.replace(" ", "-")
    return DOMAIN_ALIASES.get(squashed, squashed)


def _brief_domain(brief: object) -> object:
    if brief is None:
        return ""
    if isinstance(brief, Mapping):
        return brief.get("domain")
    return getattr(brief, "domain", "")


def _brief_text(brief: object) -> str:
    if brief is None:
        return ""
    if isinstance(brief, Mapping):
        values = [brief.get(key) for key in ("domain", "research_question", "question", "background")]
    else:
        values = [getattr(brief, key, None)
                  for key in ("domain", "research_question", "question", "background")]
    return " ".join(str(item) for item in values if item).casefold()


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
