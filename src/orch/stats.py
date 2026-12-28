"""Derive task and group statistics from stored task metadata and event logs."""

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import math
from statistics import mean
from typing import TypedDict, TypeVar

from orch.events import TurnUsage
from orch.rejections import CATEGORIES, UNCATEGORIZED
from orch.runner import check_passed
from orch.states import State
from orch.store import StoreError, TaskRecord, TaskStore


class RejectionEvent(TypedDict):
    categories: list[str]
    lesson: str | None


@dataclass
class TaskStats:
    id: str
    project: str
    tags: list[str]
    state: str
    profile: str
    start_profile: str
    escalated: bool
    merged: bool
    reviews: int
    rejections: int
    codex_turns: int
    tokens_billable: int | float
    tokens_in: int | float
    tokens_out: int | float
    worker_s: float
    failed_builds: int
    builds: int
    wall_s: float | None
    rejection_categories: dict[str, int] = field(default_factory=dict)
    lessons: list[str] = field(default_factory=list)
    rejection_events: list[RejectionEvent] = field(default_factory=list)
    model_settings: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class GroupStats:
    key: dict[str, str]
    tasks: int
    merged: int
    failed: int
    abandoned: int
    reviewed_tasks: int
    rejected_tasks: int
    rejection_rate: float | None
    rejections_per_review: float | None
    tokens_per_merged: float | None
    wall_s_per_merged: float | None
    worker_s_per_merged: float | None
    turns_per_merged: float | None
    failed_builds_per_merged: float | None
    escalated: int
    total_tokens: int | float
    model_settings: list[tuple[str, str]] = field(default_factory=list)


def _number(value: object) -> int | float:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return 0


def _wall_time(events: list[dict]) -> float | None:
    queued: datetime | None = None
    for event in events:
        if event.get("type") != "state":
            continue
        target = event.get("to")
        expected = State.QUEUED if queued is None else State.AWAITING_HUMAN
        timestamp = event.get("ts")
        if target != expected or not isinstance(timestamp, str):
            continue
        try:
            parsed = datetime.fromisoformat(timestamp)
            if queued is None:
                queued = parsed
            else:
                return (parsed - queued).total_seconds()
        except (ValueError, TypeError):
            # A malformed timestamp or incompatible timezone cannot bound the interval.
            continue
    return None


def _rejection_event(event: dict) -> RejectionEvent:
    values = event.get("categories")
    categories = []
    if isinstance(values, list) and all(isinstance(value, str) for value in values):
        categories = list(dict.fromkeys(value for value in values if value in CATEGORIES))
    lesson = event.get("lesson")
    return {"categories": categories or [UNCATEGORIZED], "lesson": lesson if isinstance(lesson, str) and lesson else None}


def task_stats(record: TaskRecord) -> TaskStats:
    events = record.events.read()
    usage = TurnUsage()
    turns = [usage.normalize(event) for event in events if event.get("type") == "agent_turn"]
    reviews = [event for event in events if event.get("type") == "review"]
    rejections = [_rejection_event(event) for event in reviews if event.get("verdict") == "changes_requested"]
    builds = [event for event in events if event.get("type") == "check" and event.get("name") == "build"
              and event.get("source") != "integration"]
    meta = record.meta
    profile = meta["profile"]
    tags = meta.get("tags")
    first_profile = turns[0].get("profile") if turns else None
    start_profile = first_profile if isinstance(first_profile, str) else profile
    return TaskStats(
        id=record.id,
        project=meta["project"],
        tags=[tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else [],
        state=meta["state"],
        profile=profile,
        start_profile=start_profile,
        escalated=start_profile != profile,
        merged=meta["state"] == State.MERGED,
        reviews=len(reviews),
        rejections=len(rejections),
        codex_turns=len(turns),
        tokens_billable=sum(
            _number(event.get("tokens_in")) - _number(event.get("tokens_cached_in")) + _number(event.get("tokens_out"))
            for event in turns
        ),
        tokens_in=sum(_number(event.get("tokens_in")) for event in turns),
        tokens_out=sum(_number(event.get("tokens_out")) for event in turns),
        worker_s=sum((_number(event.get("duration_s")) for event in turns), 0.0),
        failed_builds=sum(_number(event.get("exit")) != 0 or event.get("timed_out") is True for event in builds),
        builds=len(builds),
        wall_s=_wall_time(events),
        model_settings=sorted({(turn["model"], turn["effort"]) for turn in turns
                               if isinstance(turn.get("model"), str) and isinstance(turn.get("effort"), str)}),
        rejection_categories=dict(Counter(category for event in rejections for category in event["categories"])),
        lessons=[lesson for event in rejections if (lesson := event["lesson"]) is not None],
        rejection_events=rejections,
    )


def _group(tasks: list[TaskStats], key: dict[str, str]) -> GroupStats:
    merged = [task for task in tasks if task.merged]
    wall_times = [task.wall_s for task in merged if task.wall_s is not None]
    reviewed_tasks = sum(task.reviews > 0 for task in tasks)
    rejected_tasks = sum(task.rejections > 0 for task in tasks)
    reviews = sum(task.reviews for task in tasks)
    return GroupStats(
        key=key,
        tasks=len(tasks),
        merged=len(merged),
        failed=sum(task.state == State.FAILED for task in tasks),
        abandoned=sum(task.state == State.ABANDONED for task in tasks),
        reviewed_tasks=reviewed_tasks,
        rejected_tasks=rejected_tasks,
        rejection_rate=rejected_tasks / reviewed_tasks if reviewed_tasks else None,
        rejections_per_review=sum(task.rejections for task in tasks) / reviews if reviews else None,
        tokens_per_merged=mean(task.tokens_billable for task in merged) if merged else None,
        wall_s_per_merged=mean(wall_times) if wall_times else None,
        worker_s_per_merged=mean(task.worker_s for task in merged) if merged else None,
        turns_per_merged=mean(task.codex_turns for task in merged) if merged else None,
        failed_builds_per_merged=mean(task.failed_builds for task in merged) if merged else None,
        escalated=sum(task.escalated for task in merged),
        total_tokens=sum(task.tokens_billable for task in tasks),
        model_settings=sorted({pair for task in tasks for pair in task.model_settings}),
    )


def aggregate(tasks: Iterable[TaskStats], by: tuple[str, ...]) -> list[GroupStats]:
    if by not in (("profile",), ("tag",), ("profile", "tag")):
        raise ValueError("by must be ('profile',), ('tag',), or ('profile', 'tag')")
    groups: dict[tuple[str, ...], list[TaskStats]] = defaultdict(list)
    for task in tasks:
        if by == ("profile",):
            groups[(task.profile,)].append(task)
            continue
        for tag in set(task.tags or ["(none)"]):
            key = (tag,) if by == ("tag",) else (task.profile, tag)
            groups[key].append(task)
    return [_group(groups[key], dict(zip(by, key))) for key in sorted(groups)]


def totals(tasks: Iterable[TaskStats]) -> GroupStats:
    return _group(list(tasks), {})


_T = TypeVar("_T")


def _collect(store: TaskStore, read: Callable[[TaskRecord], _T], project: str | None,
             since: date | None, skipped: list[str] | None) -> Iterator[tuple[datetime, _T]]:
    if not store.tasks_dir.exists():
        return

    for path in sorted(store.tasks_dir.iterdir()):
        if path.name.startswith(".") or not store.exists(path.name):
            continue
        try:
            record = store.load(path.name)
            meta = record.meta
            if not isinstance(meta, dict) or not all(
                isinstance(meta.get(key), str) for key in ("state", "project", "created", "profile")
            ):
                raise ValueError("invalid task metadata")
            created = datetime.fromisoformat(meta["created"])
            if meta["state"] == State.DRAFT or (project is not None and meta["project"] != project):
                continue
            if since is not None and created.date() < since:
                continue
            # Treat timestamps without an offset as UTC for sorting.
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            yield created, read(record)
        except (StoreError, OSError, KeyError, TypeError, ValueError):
            if skipped is not None:
                skipped.append(path.name)


def collect(
    store: TaskStore, *, project: str | None = None, since: date | None = None, skipped: list[str] | None = None,
) -> list[TaskStats]:
    tasks = _collect(store, task_stats, project, since, skipped)
    return [task for _, task in sorted(tasks, key=lambda entry: entry[0])]


@dataclass
class CheckStats:
    project: str
    check: str
    runs: int = 0
    failures: int = 0
    flaky: int = 0


def collect_checks(
    store: TaskStore, *, project: str | None = None, since: date | None = None, skipped: list[str] | None = None,
) -> list[CheckStats]:
    groups: dict[tuple[str, str], CheckStats] = {}

    def read(record: TaskRecord) -> tuple[str, list[dict]]:
        return record.meta["project"], record.events.read({"check"})

    for _, (project_name, events) in _collect(store, read, project, since, skipped):
        for event in events:
            name = event.get("name")
            if not isinstance(name, str) or not name:
                continue
            key = (project_name, name)
            if key not in groups:
                groups[key] = CheckStats(*key)
            row = groups[key]
            row.runs += 1
            if not check_passed(event):
                row.failures += 1
            elif event.get("flaky"):
                row.flaky += 1

    return [groups[key] for key in sorted(groups)]
