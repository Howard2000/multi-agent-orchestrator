"""Parse Markdown task specifications with YAML frontmatter."""

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import NoReturn

import yaml


class TaskSpecError(Exception):
    """An invalid or unreadable task specification."""


@dataclass
class TaskSpec:
    id: str
    project: str
    title: str
    tags: list[str]
    profile: str | None
    files_hint: list[str]
    acceptance: list
    body: str
    source: Path | None
    milestone: str | None = None
    depends_on: list[str] = field(default_factory=list)
    base_branch: str | None = None


def parse_task_text(text: str, source: Path | None = None) -> TaskSpec:
    def fail(message: str) -> NoReturn:
        raise TaskSpecError(f"{source or '<text>'}: {message}")

    lines = text.removeprefix("\ufeff").splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        fail("missing opening frontmatter --- line")
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---"), None)
    if end is None:
        fail("missing closing frontmatter --- line")
    try:
        data = yaml.safe_load("".join(lines[1:end]))
    except (yaml.YAMLError, ValueError) as exc:
        raise TaskSpecError(f"{source or '<text>'}: invalid frontmatter YAML: {exc}") from exc
    if not isinstance(data, dict):
        fail("frontmatter must be a YAML mapping")
    for key in ("id", "project", "title"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            fail(f"{key} is required and must be a nonempty string")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", data["id"]) is None:
        fail("id must match ^[A-Za-z0-9][A-Za-z0-9._-]*$")
    for key in ("tags", "files_hint", "acceptance", "depends_on"):
        if not isinstance(data.get(key, []), list):
            fail(f"{key} must be a list")
    for key in ("tags", "files_hint", "depends_on"):
        if any(not isinstance(value, str) for value in data.get(key, [])):
            fail(f"{key} must contain only strings")
    profile = data.get("profile")
    base_branch = data.get("base_branch")
    if "base_branch" in data and (not isinstance(base_branch, str) or not base_branch.strip()):
        fail("base_branch must be a nonempty string")
    milestone = data.get("milestone")
    if milestone is not None and (not isinstance(milestone, str) or not milestone.strip()):
        fail("milestone must be a nonempty string or null")
    for dependency in data.get("depends_on", []):
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", dependency) is None:
            fail("depends_on ids must match ^[A-Za-z0-9][A-Za-z0-9._-]*$")
    if profile is not None and (not isinstance(profile, str) or not profile.strip()):
        fail("profile must be a nonempty string or null")
    return TaskSpec(data["id"], data["project"], data["title"], data.get("tags", []),
                    profile, data.get("files_hint", []), data.get("acceptance", []),
                    "".join(lines[end + 1:]).strip(), source, milestone, data.get("depends_on", []),
                    base_branch)


def parse_task(path: str | Path) -> TaskSpec:
    source = Path(path).expanduser()
    try:
        text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise TaskSpecError(f"{source}: {exc}") from exc
    return parse_task_text(text, source)
