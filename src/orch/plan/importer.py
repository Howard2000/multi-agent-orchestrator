"""Merge generic CSV planning fields without altering execution state."""

import csv
from dataclasses import dataclass
from datetime import date
from pathlib import Path
import re
from typing import Any

import yaml

from orch.config import Config
from orch.plan.model import Milestone, PlanError, PlanItem, dump_plan, load_plan
from orch.store import TaskStore
from orch.taskspec import parse_task_text


@dataclass
class ImportResult:
    plan_path: Path
    added: list[str]
    updated: list[str]
    milestones_added: list[str]
    drafts: list[Path]
    warnings: list[str]


def import_csv(config: Config, project: str, csv_path: Path, *, dry_run: bool = False) -> ImportResult:
    target = config.project(project)
    plan = load_plan(target.plan_path)
    if plan.project != project:
        raise PlanError(f"{target.plan_path}: project: expected {project!r}, got {plan.project!r}")
    result = ImportResult(target.plan_path, [], [], [], [], [])
    items = {item.id: item for item in plan.items}
    existing = set(items)
    milestones = {m.id for m in plan.milestones}
    imported: dict[str, str] = {}

    def fail(line: int, message: str) -> PlanError:
        return PlanError(f"{csv_path}: line {line}: {message}")

    def identifier(value: str, field: str, line: int) -> None:
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value) is None:
            raise fail(line, f"{field} {value!r} must match ^[A-Za-z0-9][A-Za-z0-9._-]*$")

    try:
        if target.plan_path.exists():
            original = target.plan_path.read_text(encoding="utf-8-sig")
            if any(line.strip().startswith("#") for line in original.splitlines()):
                result.warnings.append(f"{target.plan_path}: YAML comments are not preserved")
        with csv_path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            if not reader.fieldnames or "id" not in reader.fieldnames:
                raise fail(1, "required column 'id' is missing")
            while True:
                line = reader.line_num + 1
                try:
                    row = next(reader)
                except StopIteration:
                    break
                except csv.Error as exc:
                    raise fail(reader.line_num, str(exc)) from exc
                task_id = (row.get("id") or "").strip()
                identifier(task_id, "id", line)
                values = {key: (row.get(key) or "").strip()
                          for key in ("title", "milestone", "start", "end", "depends_on")}
                start, end = values["start"], values["end"]
                if bool(start) != bool(end):
                    raise fail(line, "start and end must be provided together")
                item = items.get(task_id)
                if item is None:
                    item = PlanItem(task_id, None, None, None, [], None)
                    items[task_id] = item
                    plan.items.append(item)
                if start:
                    try:
                        if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) for day in (start, end)):
                            raise ValueError("expected YYYY-MM-DD")
                        first, last = date.fromisoformat(start), date.fromisoformat(end)
                    except ValueError as exc:
                        raise fail(line, f"start/end must be ISO dates YYYY-MM-DD: {exc}") from exc
                    if last < first:
                        raise fail(line, "end must not be before start")
                    item.start, item.days = first, (last - first).days + 1
                if values["title"]:
                    item.title = values["title"]
                if milestone := values["milestone"]:
                    identifier(milestone, "milestone", line)
                    item.milestone = milestone
                    if milestone not in milestones:
                        milestones.add(milestone)
                        plan.milestones.append(Milestone(milestone, milestone, None))
                        result.milestones_added.append(milestone)
                if values["depends_on"]:
                    dependencies = [dep for dep in re.split(r"[;,\s]+", values["depends_on"]) if dep]
                    for dep in dependencies:
                        identifier(dep, "depends_on", line)
                    item.depends_on = dependencies
                if task_id not in imported:
                    (result.updated if task_id in existing else result.added).append(task_id)
                imported[task_id] = values["title"] or imported.get(task_id, task_id)

        serialized = dump_plan(plan)
        load_plan(target.plan_path, text=serialized)
        store = TaskStore(config.server.data_dir)
        drafts: dict[Path, str] = {}
        for task_id, title in imported.items():
            path = target.tasks_dir / f"{task_id}.md"
            if path.exists() or store.exists(task_id):
                continue
            item = items[task_id]
            frontmatter: dict[str, Any] = {"id": task_id, "project": project, "title": title, "tags": []}
            if item.milestone:
                frontmatter["milestone"] = item.milestone
            if item.depends_on:
                frontmatter["depends_on"] = item.depends_on
            skeleton = ("---\n" + yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False)
                        + "---\n\n## 背景\n\nTODO\n\n## 要改什么\n\nTODO\n\n"
                        + "## 不要动什么\n\nTODO\n\n## 验收标准\n\nTODO\n")
            parse_task_text(skeleton, path)
            drafts[path] = skeleton
        result.drafts = list(drafts)
        if not dry_run:
            target.plan_path.parent.mkdir(parents=True, exist_ok=True)
            target.plan_path.write_text(serialized, encoding="utf-8")
            for path, skeleton in drafts.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with path.open("x", encoding="utf-8") as stream:
                        stream.write(skeleton)
                except FileExistsError:
                    result.drafts.remove(path)
    except (OSError, UnicodeError, csv.Error) as exc:
        raise PlanError(f"{csv_path}: import: {exc}") from exc
    return result
