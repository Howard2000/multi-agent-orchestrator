"""Strict, git-friendly project plan files."""

from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
import re
from typing import Any, NoReturn

import yaml


@dataclass
class Milestone:
    id: str
    title: str
    due: date | None


@dataclass
class PlanItem:
    id: str
    milestone: str | None
    start: date | None
    days: int | None
    depends_on: list[str]
    title: str | None


@dataclass
class Plan:
    project: str
    milestones: list[Milestone]
    items: list[PlanItem]
    source: Path | None


class PlanError(Exception):
    """An invalid or unreadable project plan."""


def dump_plan(plan: Plan) -> str:
    """Serialize only plan data, preserving dataclass field order."""
    def entry(value: Milestone | PlanItem) -> dict[str, Any]:
        return {key: field.isoformat() if isinstance(field, date) else field
                for key, field in asdict(value).items()
                if field is not None and not (key == "depends_on" and not field)}

    return yaml.safe_dump({"project": plan.project,
                           "milestones": [entry(m) for m in plan.milestones],
                           "tasks": [entry(item) for item in plan.items]},
                          allow_unicode=True, sort_keys=False)


def load_plan(path: Path, *, text: str | None = None) -> Plan:
    """Load a plan, or validate supplied YAML text without filesystem access.

    A missing file represents an empty plan for its filename stem.
    """
    def fail(entry: str, message: str) -> NoReturn:
        raise PlanError(f"{path}: {entry}: {message}")

    def mapping(value: Any, entry: str, allowed: set[str]) -> dict:
        if not isinstance(value, dict):
            fail(entry, "must be a YAML mapping")
        for key in value:
            if key not in allowed:
                fail(entry, f"unknown key {key!r}")
        return value

    def string(value: Any, entry: str, *, identifier: bool = False) -> str:
        if not isinstance(value, str) or not value.strip():
            fail(entry, "must be a nonempty string")
        if identifier and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value) is None:
            fail(entry, "id must match ^[A-Za-z0-9][A-Za-z0-9._-]*$")
        return value

    def day(value: Any, entry: str) -> date | None:
        if value is None or type(value) is date:
            return value
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            try:
                return date.fromisoformat(value)
            except ValueError:
                pass
        fail(entry, "must be an ISO date YYYY-MM-DD")

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig") if text is None else text)
    except FileNotFoundError:
        return Plan(path.stem, [], [], None)
    except (OSError, UnicodeError, yaml.YAMLError, ValueError) as exc:
        raise PlanError(f"{path}: plan: {exc}") from exc
    data = mapping(data, "plan", {"project", "milestones", "tasks"})
    project = string(data.get("project"), "project")
    milestones: list[Milestone] = []
    items: list[PlanItem] = []
    for section in ("milestones", "tasks"):
        entries = data.get(section, [])
        if not isinstance(entries, list):
            fail(section, "must be a list")
        seen: set[str] = set()
        for index, value in enumerate(entries):
            entry = f"{section}[{index}]"
            allowed = {"id", "title", "due"} if section == "milestones" else {
                "id", "title", "milestone", "start", "days", "depends_on"}
            value = mapping(value, entry, allowed)
            task_id = string(value.get("id"), f"{entry}.id", identifier=True)
            entry += f" ({task_id})"
            if task_id in seen:
                fail(entry, f"duplicate id {task_id!r}")
            seen.add(task_id)
            if section == "milestones":
                milestones.append(Milestone(task_id, string(value.get("title"), f"{entry}.title"),
                                            day(value.get("due"), f"{entry}.due")))
                continue
            title = value.get("title")
            if title is not None:
                title = string(title, f"{entry}.title")
            milestone = value.get("milestone")
            if milestone is not None:
                string(milestone, f"{entry}.milestone", identifier=True)
                if milestone not in {m.id for m in milestones}:
                    fail(entry, f"unknown milestone {milestone!r}")
            start = day(value.get("start"), f"{entry}.start")
            days = value.get("days")
            if days is not None and (type(days) is not int or days <= 0):
                fail(entry, "days must be a positive integer")
            if (start is None) != (days is None):
                fail(entry, "start and days must be provided together")
            if start is not None and days is not None and days > (date.max - start).days:
                fail(entry, "start + days exceeds the date range")
            dependencies = value.get("depends_on", [])
            if not isinstance(dependencies, list):
                fail(entry, "depends_on must be a list of id strings")
            for dependency in dependencies:
                string(dependency, f"{entry}.depends_on", identifier=True)
            items.append(PlanItem(task_id, milestone, start, days, dependencies, title))
    return Plan(project, milestones, items, path)
