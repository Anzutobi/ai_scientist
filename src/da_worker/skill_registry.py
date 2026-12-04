"""Discovery and metadata parsing for Markdown skill packages."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterator, Mapping, Optional, Sequence

import yaml

SKILL_FILENAME = "SKILL.md"
_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class SkillError(RuntimeError):
    """Raised when a skill package cannot be discovered or parsed."""


@dataclass(frozen=True, slots=True)
class SkillTool:
    """Declared metadata for one callable skill script."""

    name: str
    description: str
    script: str
    script_path: Path

    def __post_init__(self) -> None:
        name = _required_string(self.name, "tool name")
        if not _TOOL_NAME_RE.fullmatch(name):
            raise SkillError(f"invalid tool name: {name}")
        object.__setattr__(self, "name", name)
        object.__setattr__(
            self,
            "description",
            _required_string(self.description, f"tool {name} description"),
        )
        object.__setattr__(
            self,
            "script",
            _required_string(self.script, f"tool {name} script"),
        )
        if not isinstance(self.script_path, Path):
            try:
                object.__setattr__(self, "script_path", Path(self.script_path))
            except (TypeError, ValueError) as exc:
                raise SkillError(f"tool {name} script_path must be a path") from exc
        if not self.script_path.is_absolute():
            raise SkillError(f"tool {name} script_path must be absolute")


@dataclass(frozen=True, slots=True)
class Skill:
    """One parsed SKILL.md package."""

    name: str
    description: str
    instructions: str
    tools: tuple[SkillTool, ...] = ()
    path: Path | str = field(default=Path())

    def __post_init__(self) -> None:
        name = _required_string(self.name, "skill name")
        if not _SKILL_NAME_RE.fullmatch(name):
            raise SkillError(f"invalid skill name: {name}")
        if not isinstance(self.path, Path):
            object.__setattr__(self, "path", Path(self.path))
        if self.path.name != SKILL_FILENAME:
            raise SkillError(f"skill path must end with {SKILL_FILENAME}")
        if self.path.parent.name != name:
            raise SkillError(
                f"skill name {name!r} does not match directory "
                f"{self.path.parent.name!r}"
            )

        tools: Sequence[Any]
        if isinstance(self.tools, (str, bytes)) or not isinstance(
            self.tools, Sequence
        ):
            raise SkillError(f"skill {name} tools must be a sequence")
        tools = self.tools
        if any(not isinstance(tool, SkillTool) for tool in tools):
            raise SkillError(f"skill {name} contains an invalid tool entry")
        for tool in tools:
            expected = _resolve_tool_script(
                self.path.parent, tool.script, tool.name
            )
            if tool.script_path != expected:
                raise SkillError(
                    f"tool {tool.name} script_path does not match safe "
                    f"resolution: {tool.script_path}"
                )

        object.__setattr__(self, "name", name)
        object.__setattr__(
            self,
            "description",
            _required_string(self.description, f"skill {name} description"),
        )
        object.__setattr__(
            self,
            "instructions",
            _required_string(self.instructions, f"skill {name} instructions"),
        )
        object.__setattr__(self, "tools", tuple(tools))


@dataclass(frozen=True, slots=True)
class SkillRegistry:
    """Ordered collection of discovered skills and their declared tools."""

    skills: tuple[Skill, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.skills, (str, bytes)) or not isinstance(
            self.skills, Sequence
        ):
            raise SkillError("registry skills must be a sequence")
        skills = tuple(self.skills)
        if any(not isinstance(skill, Skill) for skill in skills):
            raise SkillError("registry contains an invalid skill entry")

        skill_names: dict[str, Path] = {}
        tool_names: dict[str, tuple[str, Path]] = {}
        for skill in skills:
            previous_skill = skill_names.get(skill.name)
            if previous_skill is not None:
                raise SkillError(
                    f"duplicate skill name {skill.name!r}: "
                    f"{previous_skill} and {skill.path}"
                )
            skill_names[skill.name] = skill.path

            for tool in skill.tools:
                previous_tool = tool_names.get(tool.name)
                if previous_tool is not None:
                    previous_skill_name, previous_path = previous_tool
                    raise SkillError(
                        f"duplicate tool name {tool.name!r}: "
                        f"{previous_skill_name} ({previous_path}) and "
                        f"{skill.name} ({skill.path})"
                    )
                tool_names[tool.name] = (skill.name, skill.path)

        object.__setattr__(self, "skills", skills)

    @property
    def tools(self) -> tuple[SkillTool, ...]:
        return tuple(tool for skill in self.skills for tool in skill.tools)

    def get_skill(self, name: str) -> Optional[Skill]:
        return next((skill for skill in self.skills if skill.name == name), None)

    def get_tool(self, name: str) -> Optional[SkillTool]:
        return next((tool for tool in self.tools if tool.name == name), None)

    def __iter__(self) -> Iterator[Skill]:
        return iter(self.skills)

    def __len__(self) -> int:
        return len(self.skills)

    def __bool__(self) -> bool:
        return bool(self.skills)


def discover_skills(skills_dir: Path | str) -> SkillRegistry:
    """Discover immediate child skill directories in deterministic order."""

    root = Path(skills_dir)
    try:
        if not root.exists():
            return SkillRegistry()
        if not root.is_dir():
            raise SkillError(f"skills path is not a directory: {root}")
        children = sorted(root.iterdir(), key=lambda path: path.name)
    except SkillError:
        raise
    except OSError as exc:
        raise SkillError(f"could not inspect skills directory: {root}") from exc

    discovered = []
    for child in children:
        try:
            if not child.is_dir():
                continue
            path = child / SKILL_FILENAME
            if not path.is_file():
                continue
        except OSError as exc:
            raise SkillError(f"could not inspect skill directory: {child}") from exc
        discovered.append(_load_skill(path))
    return SkillRegistry(tuple(discovered))


def _load_skill(path: Path) -> Skill:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise SkillError(f"could not read skill: {path}") from exc
    metadata, instructions = _parse_frontmatter(text, path)

    name = _required_string(metadata.get("name"), f"{path} name")
    description = _required_string(
        metadata.get("description"), f"{path} description"
    )

    raw_tools = metadata.get("tools", [])
    if not isinstance(raw_tools, list):
        raise SkillError(f"{path} tools must be a list")
    tools = []
    for index, raw_tool in enumerate(raw_tools):
        if not isinstance(raw_tool, Mapping):
            raise SkillError(f"{path} tool {index} must be an object")
        tool_name = _required_string(
            raw_tool.get("name"), f"{path} tool {index} name"
        )
        script = _required_string(
            raw_tool.get("script"), f"{path} tool {index} script"
        )
        tools.append(
            SkillTool(
                name=tool_name,
                description=_required_string(
                    raw_tool.get("description"),
                    f"{path} tool {index} description",
                ),
                script=script,
                script_path=_resolve_tool_script(path.parent, script, tool_name),
            )
        )
    return Skill(
        name=name,
        description=description,
        instructions=instructions,
        tools=tuple(tools),
        path=path,
    )


def _parse_frontmatter(text: str, path: Path) -> tuple[Mapping[str, Any], str]:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise SkillError(f"{path} must start with a --- frontmatter block")
    closing = next(
        (index for index, line in enumerate(lines[1:], start=1) if line == "---"),
        None,
    )
    if closing is None:
        raise SkillError(f"{path} frontmatter is missing its closing ---")

    try:
        metadata = yaml.safe_load("\n".join(lines[1:closing]))
    except yaml.YAMLError as exc:
        raise SkillError(f"{path} contains invalid YAML: {exc}") from exc
    if not isinstance(metadata, Mapping):
        raise SkillError(f"{path} frontmatter must be a mapping")

    instructions = "\n".join(lines[closing + 1 :]).strip()
    if not instructions:
        raise SkillError(f"{path} instruction body must not be empty")
    return metadata, instructions


def _required_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise SkillError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise SkillError(f"{field_name} must not be empty")
    return cleaned


def _resolve_tool_script(
    skill_root: Path, declaration: str, tool_name: str
) -> Path:
    if "\\" in declaration:
        raise SkillError(
            f"tool {tool_name} script must use POSIX '/' separators"
        )
    posix_path = PurePosixPath(declaration)
    windows_path = PureWindowsPath(declaration)
    if (
        posix_path.is_absolute()
        or windows_path.is_absolute()
        or bool(windows_path.drive)
    ):
        raise SkillError(f"tool {tool_name} script must be relative")
    if ".." in posix_path.parts:
        raise SkillError(f"tool {tool_name} script must not contain '..'")
    if posix_path.suffix != ".py":
        raise SkillError(f"tool {tool_name} script must use the .py extension")

    try:
        root = skill_root.resolve(strict=True)
        unresolved = root.joinpath(*posix_path.parts)
        resolved = unresolved.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise SkillError(
            f"tool {tool_name} script does not exist: {declaration}"
        ) from exc
    if not resolved.is_relative_to(root):
        raise SkillError(
            f"tool {tool_name} script escapes its skill directory: {declaration}"
        )
    if not resolved.is_file():
        raise SkillError(
            f"tool {tool_name} script is not a file: {declaration}"
        )
    return resolved
