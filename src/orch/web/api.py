"""Read-only projections of task files, independent of HTTP."""

from collections import Counter, defaultdict, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import math
from os import SEEK_END, fstat
from pathlib import Path
import re
from threading import Lock
import time
from typing import Any

import psutil

from orch import __version__, autopilot, integration
from orch.config import CodexConfig, Config
from orch.events import TurnUsage, canonical_event, canonical_types
from orch.plan import gantt
from orch.plan.model import PlanError, load_plan
from orch.plan.progress import collect_progress
from orch.quota import WorkerBlock, worker_blocks
from orch.runner import check_status
from orch.scheduler import RUNNING_STATES, WAITING_STATES, driver_alive
from orch.states import TERMINAL, State
from orch.store import TaskRecord, TaskStore
from orch.taskspec import TaskSpecError
from orch.workers.codex import display_command, session_file


TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
FILE_NAME = re.compile(r"[A-Za-z0-9._-]+")
FILE_LIMIT = 2 * 1024 * 1024
ACTIVITY_TAIL = 64 * 1024
MAX_TURNS = 20
TRUNCATED = "\n[truncated at 2 MB]\n"


class APIError(Exception):
    """An API lookup or input error with an HTTP status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def get_config(config: Config) -> dict[str, Any]:
    return {"version": __version__, "data_dir": str(config.server.data_dir),
            "projects": sorted(config.projects),
            "limits": {key: getattr(config.limits, key) for key in (
                "max_parallel_workers", "max_fix_rounds", "max_review_rounds",
                "token_budget_per_task")}}


def task_record(store: TaskStore, task_id: str) -> TaskRecord:
    if TASK_ID.fullmatch(task_id) is None:
        raise APIError(400, f"Invalid task id: {task_id!r}")
    if not store.exists(task_id):
        raise APIError(404, f"Unknown task: {task_id}")
    return store.load(task_id)


def quota_until(config: Config, record: TaskRecord, alive: bool, blocks: dict[str, WorkerBlock],
                events: list[dict] | None = None) -> str | None:
    profile_name = record.meta.get("profile")
    profile = config.profiles.get(profile_name) if isinstance(profile_name, str) else None
    block = blocks.get(profile.worker) if profile else None
    if block is None:
        return None
    if not alive:
        return block.until.isoformat() if record.state in WAITING_STATES else None
    last = next((event for event in reversed(events if events is not None else record.events.read({"quota"}))
                 if event.get("type") == "quota"), None)
    if last and last.get("phase") == "wait" and last.get("worker") == block.worker:
        return block.until.isoformat()
    return None


def quota_status(config: Config) -> list[dict[str, Any]]:
    return [dict(asdict(block), until=block.until.isoformat())
            for block in worker_blocks(config.server.data_dir, datetime.now().astimezone())]


def list_tasks(config: Config, store: TaskStore) -> list[dict[str, Any]]:
    summaries = []
    blocks = {block.worker: block for block in worker_blocks(config.server.data_dir, datetime.now().astimezone())}
    records = store.list()
    states = {record.id: record.state for record in records}
    for record in records:
        meta = record.meta
        alive = driver_alive(record)
        waiting = record.state in WAITING_STATES and not alive
        alerts = []
        events = record.events.read()
        failed = next((event for event in reversed(events)
                       if event.get("type") == "state" and event.get("to") == "failed"), None)
        if failed is not None:
            alerts.append(f"failed:{failed.get('reason', 'unknown')}")
        if any(event.get("type") == "audit" and event.get("violations") for event in events):
            alerts.append("audit")
        budget = meta.get("token_budget_per_task", config.limits.token_budget_per_task)
        if budget is not None and meta.get("tokens_billable", 0) > budget:
            alerts.append("budget")
        if record.state not in TERMINAL and not alive and not waiting and not record.state.value.startswith("awaiting_"):
            alerts.append("stalled")
        if record.state == State.AWAITING_HUMAN:
            alerts.append("needs_human")
        summary = {key: meta.get(key) for key in (
            "id", "project", "title", "state", "profile", "round", "created", "updated")}
        summary.update(review_rounds=meta.get("review_rounds", 0),
                       tokens_billable=meta.get("tokens_billable", 0),
                       driver_alive=alive, driver_dead=record.state in RUNNING_STATES and not alive,
                       waiting=waiting, alerts=alerts, quota_until=quota_until(config, record, alive, blocks, events))
        if waiting:
            try:
                dependencies = [] if meta.get("ignore_deps") else record.spec().depends_on
                summary["blocked_by"] = [task_id for task_id in dependencies if states.get(task_id) != State.MERGED]
            except (TaskSpecError, OSError, UnicodeError):
                summary["blocked_by"] = None
        summaries.append(summary)
    return sorted(summaries, key=lambda item: datetime.fromisoformat(item["updated"]), reverse=True)


def task_detail(store: TaskStore, task_id: str) -> dict[str, Any]:
    record = task_record(store, task_id)
    report = record.dir / "report.md"
    return {"meta": record.meta,
            "report": report.read_text(encoding="utf-8-sig", errors="replace") if report.is_file() else None,
            "rounds": sorted(p.name for p in (record.dir / "rounds").glob("*") if p.is_file()),
            "reviews": sorted(p.name for p in (record.dir / "reviews").glob("*") if p.is_file()),
            "has_worktree": bool(record.meta.get("worktree") and Path(record.meta["worktree"]).is_dir())}


def task_events(store: TaskStore, task_id: str, *, after: int = 0,
                types: set[str] | None = None) -> dict[str, Any]:
    record = task_record(store, task_id)
    if after < 0:
        raise APIError(400, "after must be a nonnegative integer")
    events: list[dict[str, Any]] = []
    count = 0
    if types is not None:
        types = canonical_types(types)
    if record.events.path.is_file():
        with record.events.path.open(encoding="utf-8-sig", errors="replace") as stream:
            for count, line in enumerate(stream, 1):
                if count <= after:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                event = canonical_event(event)
                name = event.get("type")
                if types is None or (isinstance(name, str) and name in types):
                    events.append(event)
    return {"events": events, "next": count}


def task_sessions(store: TaskStore, task_id: str, config: Config | None = None) -> list[dict[str, Any]]:
    sessions: dict[str, dict[str, Any]] = {}
    workers: dict[str, str] = {}
    timestamps: defaultdict[str, list[datetime]] = defaultdict(list)
    restarted = False
    for event in task_events(store, task_id, types={"agent_turn", "state"})["events"]:
        if event["type"] == "state":
            restarted |= event.get("restart") is True
            continue
        session = event.get("session")
        if not isinstance(session, str) or not session:
            continue
        if session not in sessions:
            sessions[session] = {"session": session, "rounds": [], "first_ts": event.get("ts"),
                                 "last_ts": None, "profiles": [], "restarted": restarted}
            restarted = False
        entry = sessions[session]
        entry["last_ts"] = event.get("ts")
        number, profile = event.get("round"), event.get("profile")
        if type(number) is int and number not in entry["rounds"]:
            entry["rounds"].append(number)
        if isinstance(profile, str) and profile not in entry["profiles"]:
            entry["profiles"].append(profile)
        if config is not None:
            worker, ts = event.get("worker"), event.get("ts")
            if isinstance(worker, str) and worker:
                workers.setdefault(session, worker)
            if isinstance(ts, str):
                try:
                    timestamps[session].append(datetime.fromisoformat(ts))
                except ValueError:
                    pass
    # An `agent_turn` event is only written when a turn ends; the turn running now is known from
    # meta (its session id is persisted as soon as the worker reports it).
    meta = task_record(store, task_id).meta
    current = meta.get("session")
    running = meta.get("state") in {state.value for state in RUNNING_STATES} and bool(current)
    if running and isinstance(current, str) and current not in sessions:
        profiles = [meta["profile"]] if isinstance(meta.get("profile"), str) else []
        sessions[current] = {"session": current, "rounds": [], "first_ts": None, "last_ts": None,
                             "profiles": profiles, "restarted": restarted}
    for session, entry in sessions.items():
        entry["running"] = running and session == current
        first_profile = next(iter(entry["profiles"]), None)
        if entry["running"]:
            if type(meta.get("round")) is int and meta["round"] not in entry["rounds"]:
                entry["rounds"].append(meta["round"])
            if isinstance(meta.get("profile"), str) and meta["profile"] not in entry["profiles"]:
                entry["profiles"].append(meta["profile"])
        entry["rounds"].sort()
        entry["path"] = None
        if config is not None:
            profile_config = config.profiles.get(first_profile) if isinstance(first_profile, str) else None
            worker_config = config.workers.get(workers.get(session, profile_config.worker if profile_config else "codex"))
            if isinstance(worker_config, CodexConfig):
                try:
                    home = worker_config.codex_home().absolute()
                except (OSError, RuntimeError):
                    continue
                path = session_file(home, session, timestamps[session])
                if path is not None:
                    entry["path"] = str(path)
    return list(sessions.values())


def task_file(store: TaskStore, task_id: str, category: str, name: str) -> str:
    record = task_record(store, task_id)
    if category not in {"rounds", "reviews"} or FILE_NAME.fullmatch(name) is None or name in {".", ".."}:
        raise APIError(400, "Invalid task file category or name")
    root = (record.dir / category).resolve()
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise APIError(404, f"Unknown task file: {name}")
    return _read_capped(path)


def _patch_stat(patch: str) -> str:
    """A `git diff --stat`-like summary of a saved patch (its worktree is gone)."""
    counts: dict[str, list[int]] = {}
    current = None
    for line in patch.splitlines():
        if line == "-- ":  # format-patch signature separator: the diff has ended
            current = None
        elif line.startswith("diff --git "):
            current = line.rsplit(" b/", 1)[-1]
            counts.setdefault(current, [0, 0])
        elif current is not None and line.startswith("+") and not line.startswith("+++ "):
            counts[current][0] += 1
        elif current is not None and line.startswith("-") and not line.startswith("--- "):
            counts[current][1] += 1
    width = max((len(path) for path in counts), default=0)
    lines = [f" {path.ljust(width)} | {added + removed} {'+' * min(added, 40)}{'-' * min(removed, 40)}"
             for path, (added, removed) in counts.items()]
    added = sum(a for a, _ in counts.values())
    removed = sum(r for _, r in counts.values())
    lines.append(f" {len(counts)} files changed, {added} insertions(+), {removed} deletions(-)")
    return "\n".join(lines) + "\n"


def _read_capped(path: Path) -> str:
    with path.open("rb") as stream:
        data = stream.read(FILE_LIMIT + 1)
    return data[:FILE_LIMIT].decode("utf-8-sig", errors="replace") + (TRUNCATED if len(data) > FILE_LIMIT else "")


def task_diff(config: Config, store: TaskStore, task_id: str, *, stat: bool = False) -> str:
    from orch.cli import _task_diff

    record = task_record(store, task_id)
    if record.meta.get("worktree") and Path(record.meta["worktree"]).is_dir():
        return _task_diff(config, record, stat=stat)
    if saved := record.meta.get("patch"):
        patch = Path(saved)
        if not patch.is_absolute():
            patch = record.dir / patch
        if patch.is_file():
            text = _read_capped(patch)
            return _patch_stat(text) if stat else text
    raise APIError(404, f"{task_id}: no worktree or approved patch")


def _process_fields(started: float) -> dict[str, Any]:
    return {"started": datetime.fromtimestamp(started, timezone.utc).isoformat(),
            "elapsed_s": max(0, time.time() - started)}


def _rss_mb(process: psutil.Process) -> float:
    return process.memory_info().rss / (1024 * 1024)


def _descendants(process: psutil.Process, *, parents: bool = False) -> list[dict[str, Any]]:
    tree = []
    for child in process.children(recursive=True):
        try:
            node = {"pid": child.pid, "name": child.name(), "rss_mb": _rss_mb(child)}
            if parents:
                node["ppid"] = child.ppid()
            tree.append(node)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return tree


def _worker(record: TaskRecord) -> dict[str, Any] | None:
    for child in record.meta.get("children", []):
        pid, created = child.get("pid"), child.get("created")
        if not pid or created is None:
            continue
        try:
            process = psutil.Process(pid)
            started = process.create_time()
            if abs(started - created) > 1 or not process.is_running():
                continue
            worker = {"pid": pid, "role": child.get("role"), **_process_fields(started),
                      "cpu_percent": None, "rss_mb": None, "tree": []}
            try:
                if process.status() == psutil.STATUS_ZOMBIE:
                    continue
                worker["cpu_percent"] = process.cpu_percent(interval=0.05)
                worker["rss_mb"] = _rss_mb(process)
                worker["tree"] = _descendants(process, parents=True)
            except psutil.AccessDenied:
                pass
            return worker
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return None


def _activity_summary(event: dict[str, Any]) -> str:
    event_type = event["type"]
    kind = event.get("kind")
    if event_type == "state":
        text = f"{event.get('from') or 'start'} → {event.get('to', '?')}"
        if reason := event.get("reason"):
            text += f" ({reason})"
    elif event_type == "check":
        name = event.get("name") or event_type
        text = f"{name} {check_status(event)}"
        if event.get("timed_out"):
            text += " (timed out)"
    elif kind == "file_change":
        text = "changed " + ", ".join(event.get("paths", []))
    elif event.get("cmd"):
        text = "$ " + display_command(event["cmd"])
    else:
        text = event.get("message") or event.get("msg") or kind or event_type
    summary = " ".join(line.strip() for line in str(text).splitlines())
    return summary if len(summary) <= 240 else summary[:239] + "…"


def _last_activity(record: TaskRecord) -> dict[str, Any] | None:
    try:
        with record.events.path.open("rb") as stream:
            size = stream.seek(0, SEEK_END)
            stream.seek(max(0, size - ACTIVITY_TAIL))
            lines = stream.read(min(size, ACTIVITY_TAIL)).split(b"\n")
    except OSError:
        return None
    for line in reversed(lines):
        try:
            event = json.loads(line.decode("utf-8-sig"))
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        event = canonical_event(event)
        if (event.get("round") == record.round
                and event.get("type") in ("agent_event", "check", "state")):
            return {"ts": event.get("ts"), "type": event["type"], "kind": event.get("kind"),
                    "summary": _activity_summary(event)}
    return None


@dataclass
class _TurnHistory:
    identity: tuple[int, int]
    offset: int = 0
    usage: TurnUsage = field(default_factory=TurnUsage)
    turns: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MAX_TURNS))


_turn_cache: dict[Path, _TurnHistory] = {}
_turn_lock = Lock()


def _count(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def _duration(value: Any) -> float | None:
    if type(value) in (int, float):
        try:
            if math.isfinite(value) and value >= 0:
                return float(value)
        except OverflowError:
            pass
    return None


def _read_turns(path: Path) -> list[dict[str, Any]]:
    # The caller holds _turn_lock while reading and pruning the cache.
    try:
        with path.open("rb") as stream:
            stat = fstat(stream.fileno())
            identity = (stat.st_dev, stat.st_ino)
            history = _turn_cache.get(path)
            if history is None or history.identity != identity or stat.st_size < history.offset:
                history = _turn_cache[path] = _TurnHistory(identity)
            stream.seek(history.offset)
            while (line := stream.readline()).endswith(b"\n"):
                history.offset += len(line)
                try:
                    event = json.loads(line.decode("utf-8-sig"))
                except (ValueError, RecursionError):
                    continue
                if not isinstance(event, dict):
                    continue
                event = canonical_event(event)
                if event.get("type") == "agent_turn":
                    event = history.usage.normalize(event)
                    tokens = _count(event.get("tokens_in")) - _count(event.get("tokens_cached_in"))
                    ok = event.get("ok")
                    history.turns.append({"round": _count(event.get("round")),
                                          "tokens": tokens + _count(event.get("tokens_out")),
                                          "duration_s": _duration(event.get("duration_s")),
                                          "ok": ok if isinstance(ok, bool) else None})
            return [turn.copy() for turn in history.turns]
    except OSError:
        _turn_cache.pop(path, None)
        return []


def list_agents(config: Config, store: TaskStore) -> list[dict[str, Any]]:
    agents = []
    event_paths = []
    blocks = {block.worker: block for block in worker_blocks(config.server.data_dir, datetime.now().astimezone())}
    for record in store.list():
        if not driver_alive(record):
            continue
        meta = record.meta
        profile_name = meta.get("profile")
        profile = config.profiles.get(profile_name) if isinstance(profile_name, str) else None
        total = meta.get("tokens_billable", 0)
        agent = {key: meta.get(key) for key in ("project", "title", "profile", "round", "session", "validation_mode")}
        agent.update(task=record.id, state=record.state.value, pid=meta["pid"], started=None,
                     elapsed_s=None, cpu_percent=None, rss_mb=None, children=[],
                     quota_until=quota_until(config, record, True, blocks),
                     model=profile.model_label if profile else None, effort=profile.effort_label if profile else None,
                     tokens_billable=total, tokens_cycle=total - meta.get("budget_base", 0),
                     budget=meta.get("token_budget_per_task", config.limits.token_budget_per_task))
        try:
            process = psutil.Process(meta["pid"])
            agent.update(_process_fields(process.create_time()))
            # A newly constructed Process has no previous CPU sample.
            agent["cpu_percent"] = process.cpu_percent(interval=0.05)
            agent["rss_mb"] = _rss_mb(process)
            agent["children"] = _descendants(process)
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            pass
        agent.update(worker=_worker(record), last_activity=_last_activity(record))
        agents.append(agent)
        event_paths.append(record.events.path)
    with _turn_lock:
        for path in _turn_cache.keys() - set(event_paths):
            del _turn_cache[path]
        for agent, path in zip(agents, event_paths):
            agent["turns"] = _read_turns(path)
    return agents


def autopilot_runs(config: Config, *, milestones: bool = False) -> list[dict[str, Any]]:
    runs = autopilot.list_runs(config, include_events=True)
    if not milestones:
        return runs
    rows = {(r["project"], r["milestone"]): r for r in runs}
    store = TaskStore(config.server.data_dir)
    for project, settings in config.projects.items():
        errors: list[str] = []
        try:
            plan = load_plan(settings.plan_path)
        except PlanError as exc:
            plan = None
            errors.append(str(exc))
        try:
            entries = {e.milestone: e for e in integration.list_branches(config, project)}
        except (integration.IntegrationError, ValueError) as exc:
            entries = {}
            errors.append(str(exc))
        error = "\n".join(errors)
        goals = {m.id: m.title for m in plan.milestones} if plan is not None else {}
        existing = [m for p, m in rows if p == project]
        ids = dict.fromkeys([*goals, *entries, *existing])
        for milestone in ids:
            entry = entries.get(milestone)
            key = project, milestone
            if key not in rows:
                branch = entry.branch if entry else settings.integration_prefix + integration.milestone_slug(milestone)
                rows[key] = dict(project=project, milestone=milestone, branch=branch, status="planned",
                                 budgets=asdict(config.autopilot), usage={}, counters={}, events=[])
            row = rows[key]
            row.update(title=goals.get(milestone, milestone), registered=entry is not None,
                       plan_items=integration.plan_items(plan, milestone, store) if plan is not None else [],
                       merged_count=len(entry.merges) if entry else row.get("counters", {}).get("tasks_merged", 0))
            if errors:
                row["error"] = error
            if entry and entry.state == "closed":
                row["status"] = "accepted" if entry.accepted else "closed"
                if entry.accepted:
                    row["updated"] = entry.accepted["ts"]
        if errors and not existing:
            rows[project, ""] = dict(project=project, milestone="", status="error", error=error, branch="",
                                     budgets={}, usage={}, counters={}, events=[], plan_items=[], merged_count=0)
    return list(rows.values())


def milestone_acceptance(config: Config, store: TaskStore, project: str, milestone: str) -> dict[str, Any]:
    try:
        branch = integration.milestone_branch(config, project, milestone)
        return integration.acceptance(config, store, project, branch)
    except integration.UnknownIntegration as exc:
        # A lookup can fail before acceptance reaches plan validation.
        if project in config.projects:
            load_plan(config.projects[project].plan_path)
        raise APIError(404, str(exc)) from exc
    except integration.IntegrationError as exc:
        raise APIError(500, str(exc)) from exc


def slots(config: Config, store: TaskStore) -> dict[str, Any]:
    live: Counter[str] = Counter()
    waiting: Counter[str] = Counter()
    for record in store.list():
        if driver_alive(record):
            live[record.meta["project"]] += 1
        elif record.state in WAITING_STATES:
            waiting[record.meta["project"]] += 1
    return {"global": {"limit": config.limits.max_parallel_workers, "used": live.total()},
            "quota": quota_status(config),
            "projects": {name: {"limit": project.max_parallel_tasks, "used": live[name], "waiting": waiting[name]}
                         for name, project in config.projects.items()}}


def project_progress(config: Config, name: str, *, as_gantt: bool = False) -> dict[str, Any]:
    if name not in config.projects:
        raise APIError(404, f"Unknown project: {name}")
    progress = collect_progress(config, name)
    if as_gantt:
        return json.loads(gantt.to_json(progress, gantt.gantt_rows(progress)))
    return json.loads(json.dumps(asdict(progress), default=lambda value: value.isoformat()))
