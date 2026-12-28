"""Run one milestone at a time against its registered integration branch."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from functools import lru_cache
import json
import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys
from tempfile import NamedTemporaryFile
import threading
import time
from types import ModuleType
from typing import Any, TypeVar
from uuid import uuid4

import yaml

from orch import doctor, integration, onboarding, ops, planner, programs
from orch.autopilot_help import explain
from orch.config import ClaudeCodeConfig, CodexConfig, Config, ConfigError, Profile, parse_config, resolve_profile
from orch.events import EventLog
from orch.launch import background_options, console_python, launch_driver
from orch.locks import FileLock, LockError, read_bytes_with_retry, read_text_with_retry
from orch.plan.model import PlanItem, load_plan
from orch.proc import process_created
from orch.scheduler import RUNNING_STATES, WAITING_STATES, driver_alive, schedule
from orch.server_state import read_state
from orch.states import State
from orch.store import StoreError, TaskRecord, TaskStore, _replace_with_retry
from orch.taskspec import TaskSpecError, parse_task
from orch.workers import _version, check_worker_quota, get_worker, merge_env


_Answer = TypeVar("_Answer", bound=planner.SpecDraft | planner.PlannerReview)
_NO_COST = "roles.reviewer.profile returned no cost for autopilot.planner_cost_budget_usd"
_MERGE_FAILURES = {"integration_conflict", "integration_verify_failed"}


class AutopilotError(Exception):
    """A milestone run cannot be started or controlled."""


class _Stop(Exception):
    """A durable stop condition reached between actions."""

    def __init__(self, reason: str, *, message: str | None = None) -> None:
        super().__init__(reason)
        self.message = message


class _RunLock(FileLock):
    def _remove_stale(self) -> None:
        # FileLock already recovers a missing PID. A reused PID also cannot own
        # a lock that predates the creation of the current process with that PID.
        before = self.path.stat()
        try:
            pid = int(self.path.read_text(encoding="utf-8-sig"))
        except (ValueError, UnicodeError):
            super()._remove_stale()
            return
        created = process_created(pid) if pid > 0 else None
        if created is None or created <= before.st_mtime + 1:
            super()._remove_stale()
            return
        after = self.path.stat()
        if (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns):
            self.path.unlink()


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="microseconds")


@dataclass
class RunState:
    project: str
    milestone: str
    branch: str
    status: str
    pid: int
    pid_created: float | None
    started: str
    updated: str
    stop_reason: str | None
    current_task: str | None
    counters: dict[str, int]
    usage: dict[str, int | float]
    budgets: dict[str, int | float | None]
    base_branch: str = ""
    submitted_ids: list[str] = field(default_factory=list)
    failed_ids: dict[str, str] = field(default_factory=dict)
    waiting_state: str | None = None
    waiting: dict[str, Any] | None = None
    quota_wait_s: float = 0
    unavailable_attempts: int = 0
    restarts: int = 0
    pending_action: str | None = None
    pending_planner: dict[str, Any] = field(default_factory=dict)
    parked: dict[str, str] = field(default_factory=dict)
    parked_reviews: dict[str, dict[str, Any]] = field(default_factory=dict)


def _project_dir(config: Config, project: str) -> Path:
    config.project(project)
    component = PureWindowsPath(project)
    if component.parts != (project,) or component.anchor or project == ".." or ":" in project:
        raise AutopilotError(f"Invalid project name {project!r}")
    return config.server.data_dir / "autopilot" / project


def run_directory(config: Config, project: str, milestone: str) -> Path:
    settings = config.project(project)
    branch = integration.branch_for(settings, milestone)
    return _project_dir(config, project) / branch.removeprefix(settings.integration_prefix)


def _alive(data: dict) -> bool:
    pid, created = data.get("pid"), data.get("pid_created")
    return type(pid) is int and pid > 0 and created is not None and process_created(pid) == created


def _active(data: dict) -> bool:
    return data["status"] in {"running", "stopping"}


def _read(path: Path) -> dict:
    try:
        data = json.loads(read_text_with_retry(path))
        if not isinstance(data, dict):
            raise ValueError("expected an object")
        return data
    except (OSError, ValueError) as exc:
        raise AutopilotError(f"{path}: {exc}") from exc


@dataclass
class _RestartSettings:
    path: Path
    data_dir: Path
    content: bytes | None = None
    decision: Config | str | None = None
    warning: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def _parse(self, content: bytes) -> Config | str:
        try:
            fresh = parse_config(yaml.safe_load(content.decode("utf-8-sig")), self.path)
            if fresh.server.data_dir.resolve() != self.data_dir.resolve():
                self.warning = f"server.data_dir changed from {self.data_dir} to {fresh.server.data_dir}"
                return "data_dir_changed"
        except (ConfigError, yaml.YAMLError, OSError, ValueError, RuntimeError) as exc:
            self.warning = str(exc)
            return "invalid_config"
        self.warning = None
        return fresh

    def read(self, *, report: bool = False) -> Config | str:
        # The API, tray and server can scan concurrently. Cache failures too,
        # but only consume the warning on a server scan.
        with self.lock:
            try:
                content = read_bytes_with_retry(self.path)
            except OSError as exc:
                if self.content is not None or self.decision is None:
                    self.content = None
                    self.decision, self.warning = "invalid_config", str(exc)
            else:
                if content != self.content:
                    self.decision = self._parse(content)
                    self.content = content
            assert self.decision is not None
            if report and self.warning is not None:
                print(f"orch serve autopilot: automatic restart blocked ({self.decision}) for {self.path}: "
                      f"{self.warning}", file=sys.stderr, flush=True)
                self.warning = None
            return self.decision


@lru_cache(maxsize=8)
def _restart_settings(path: Path, data_dir: Path) -> _RestartSettings:
    return _RestartSettings(path, data_dir)


def _restart_block(config: Config, directory: Path, data: dict,
                   abort: threading.Event | None = None) -> str | None:
    project = data.get("project")
    if not isinstance(project, str) or project not in config.projects:
        return "missing_project"
    branch = data.get("branch")
    if isinstance(branch, str):
        try:
            entry = integration.get(config, project, branch, abort=abort)
        except (integration.IntegrationError, LockError):
            return "invalid_registry"
        if entry and entry.state == "closed":
            return "closed"
    try:
        state = RunState(**data)
    except TypeError:
        return "invalid_state"
    if (not isinstance(state.updated, str) or not isinstance(state.milestone, str)
            or type(state.restarts) is not int):
        return "invalid_state"
    if state.status != "running" or (directory / "STOP").exists():
        return "stop_requested"
    if not config.autopilot.auto_restart:
        return "disabled"
    if state.restarts >= config.autopilot.auto_restart:
        return "limit"
    try:
        if directory != run_directory(config, project, state.milestone):
            return "invalid_state"
    except (AutopilotError, integration.IntegrationError):
        return "invalid_branch"
    return None


def _restart_status(config: Config, directory: Path, data: dict,
                    abort: threading.Event | None = None) -> str:
    block = _restart_block(config, directory, data, abort)
    if block and block != "limit":
        return block
    try:
        server = read_state(config.server.data_dir)
    except OSError:
        server = None
    if server and server.schedule_interval != 0:
        # Don't notify the tray about the last attempt while the server still owns it.
        lock = directory.parent.with_name(directory.parent.name + ".lock")
        try:
            if int(lock.read_text(encoding="utf-8-sig")) == server.pid:
                return "restarting"
        except (OSError, ValueError):
            pass
        return block or "pending"
    return block or "no_server"


def list_runs(config: Config, project: str | None = None, *,
              include_events: bool = False, explain_stops: bool = False,
              abort: threading.Event | None = None) -> list[dict[str, Any]]:
    paths = (_project_dir(config, project).glob("*/state.json") if project is not None else
             (config.server.data_dir / "autopilot").glob("*/*/state.json"))
    runs = []
    current: Config | str | None = None
    for path in sorted(paths):
        if abort is not None and abort.is_set():
            break
        data = _read(path)
        dead = _active(data) and not _alive(data)
        if dead:
            if current is None:
                current = _restart_settings(config.path, config.server.data_dir).read()
            status = current if isinstance(current, str) else _restart_status(current, path.parent, data, abort)
            if status == "closed":
                data["status"] = "closed"
                dead = False
            else:
                data["restart_status"] = status
        data["dead"] = dead
        if include_events:
            try:
                data["events"] = EventLog(path.with_name("events.jsonl"), data["milestone"]).tail(20)
            except OSError:
                data["events"] = []
        if explain_stops and (data["dead"] or data["status"] == "stopped" or data.get("parked")):
            data["explanation"] = asdict(explain(data, TaskStore(config.server.data_dir)))
        runs.append(data)
    return runs


def _write(directory: Path, state: RunState) -> None:
    state.updated = _now()
    path = directory / "state.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(asdict(state), indent=2, ensure_ascii=False), encoding="utf-8")
    _replace_with_retry(temp, path)


def _save(directory: Path, state: RunState) -> None:
    # stop() uses the same short lock. A poll must never overwrite its stopping
    # status, nor may a late stop overwrite the loop's terminal state.
    with _RunLock(directory / "state.lock", timeout=None):
        if state.status == "running" and (directory / "STOP").exists():
            state.status = "stopping"
        _write(directory, state)


def stop(config: Config, project: str, *, milestone: str | None = None) -> Path:
    for path in sorted(_project_dir(config, project).glob("*/state.json")):
        with _RunLock(path.parent / "state.lock", timeout=None):
            data = _read(path)
            if (milestone is None or data["milestone"] == milestone) and _active(data) and _alive(data):
                (path.parent / "STOP").touch()
                state = RunState(**data)
                state.status = "stopping"
                _write(path.parent, state)
                return path.parent
    raise AutopilotError(f"{project}: no live autopilot run")


@contextmanager
def _ownership(config: Config, project: str, *, handoff: bool = False,
               abort: threading.Event | None = None) -> Iterator[None]:
    project_dir = _project_dir(config, project)
    path = project_dir.with_name(project_dir.name + ".lock")
    with _RunLock(path, timeout=10 if handoff else 0.2, abort=abort) as lock:
        if not lock.acquired:
            raise AutopilotError(f"{project}: autopilot already running ({path})")
        yield


def _milestone_plan(config: Config, project: str, milestone: str) -> tuple[str, list[PlanItem]]:
    path = config.project(project).plan_path
    plan = load_plan(path)
    goal = next((m for m in plan.milestones if m.id == milestone), None)
    if plan.project != project or goal is None:
        raise AutopilotError(f"{path}: unknown milestone {milestone!r} for {project}")
    items = [i for i in plan.items if i.milestone == milestone]
    return goal.title, items


def _start_lock(config: Config, project: str, milestone: str, abort: threading.Event | None = None) -> FileLock:
    settings = config.project(project)
    return integration._branch_lock(config, settings, integration.branch_for(settings, milestone), abort=abort)


def _check_abort(abort: threading.Event | None) -> None:
    if abort is not None and abort.is_set():
        raise AutopilotError("Autopilot start interrupted")


def _preflight(config: Config, state: RunState, items: list[PlanItem], abort: threading.Event | None = None,
               report_quota: bool = False) -> None:
    _check_abort(abort)
    project = config.project(state.project)
    store = TaskStore(config.server.data_dir)
    reviewer = config.roles.reviewer
    needs_planner = reviewer is None
    problems: list[str] = []
    if project.prepare:
        status, detail = doctor.probe_prepare_git(project)
        if status != "ok":
            problems.append(detail)
    profiles: dict[str, Profile] = {}
    for item in items:
        _check_abort(abort)
        try:
            record = store.load(item.id) if store.exists(item.id) else None
            if record and record.state == State.MERGED:
                continue
            path = planner.spec_path(config, state.project, item.id)
            if record and not path.is_file():
                # A submitted task keeps its spec even if the planning copy was removed.
                path = record.dir / "task.md"
            if path.is_file():
                spec = parse_task(path)
                profile = resolve_profile(config, spec.tags, spec.profile)
            else:
                needs_planner = True
                profile = config.profile(config.routing.default)
            profiles[profile.worker] = profile
        except (ConfigError, TaskSpecError, StoreError, planner.PlannerError) as exc:
            problems.append(f"{item.id}: {exc}")
    extra_profiles = list(config.routing.ladder)
    if reviewer:
        extra_profiles.append(reviewer.profile)
    for name in extra_profiles:
        profile = config.profile(name)
        profiles[profile.worker] = profile

    for name, profile in profiles.items():
        _check_abort(abort)
        worker = get_worker(config, profile)
        settings = config.workers[name]
        # The parsed config folds these alternative keys into the same field.
        if isinstance(settings, CodexConfig):
            key = "codex.wrapper or workers.codex.wrapper" if name == "codex" else f"workers.{name}.wrapper"
            label = f"{key} ({settings.wrapper})"
        elif isinstance(settings, ClaudeCodeConfig):
            label = f"workers.{name}.wrapper or workers.{name}.executable ({settings.executable})"
        else:
            label = f"workers.{name}.executable ({settings.executable})"
        if reviewer and profile.name == reviewer.profile:
            label += f" for roles.reviewer.profile {reviewer.profile!r}"
            if not worker.supports_read_only():
                problems.append(f"{label}: worker does not support read-only review")
            if state.budgets["planner_cost_budget_usd"] is not None and not worker.reports_cost():
                problems.append(f"{label}: autopilot.planner_cost_budget_usd requires cost reporting")
        try:
            status, detail = doctor.probe_version(worker)
        except Exception as exc:
            status, detail = "fail", str(exc)
        if status != "ok" or not detail:
            program = str(settings.wrapper) if isinstance(settings, CodexConfig) else settings.executable
            if programs.resolve(program, merge_env(settings.env)) is None:
                detail = f"{program} not found on PATH"
            problems.append(f"{label}: --version failed ({detail})")
        _check_abort(abort)
        if report_quota:
            status, detail = doctor.probe_quota(worker, abort)
            print(f"remaining_quota\t{status}\t{detail}", file=sys.stderr, flush=True)
            _check_abort(abort)
        if isinstance(settings, CodexConfig) and settings.sandbox_preflight:
            try:
                status, detail = doctor.probe_sandbox(worker, settings, project, config.server.data_dir,
                                                      abort or threading.Event())
            except Exception as exc:
                status, detail = "fail", str(exc)
            if status != "ok":
                hint = doctor.sandbox_repair_hint(settings)
                problems.append(f"{label}: sandbox preflight failed ({detail}) {hint}".rstrip())

    _check_abort(abort)
    program = config.planner.executable
    if needs_planner and not _version(program, "utf-8", config.planner.env):
        detail = ("--version failed" if programs.resolve(program, merge_env(config.planner.env))
                  else f"{program} not found on PATH")
        problems.append(f"planner.executable ({program}): {detail}")
    _check_abort(abort)
    if problems:
        raise AutopilotError("Autopilot preflight failed:\n- " + "\n- ".join(problems))


def current_budgets(config: Config) -> dict[str, int | float | None]:
    budgets = asdict(config.autopilot)
    budgets.pop("auto_restart")
    return budgets


def budget_summary(config: Config, previous: dict | None = None) -> str:
    def display(value: int | float | None) -> str:
        return "unlimited" if value is None else str(value)

    lines = ["Budgets from the current configuration:"]
    for key, value in current_budgets(config).items():
        change = ""
        if previous is not None and key in previous and previous[key] != value:
            change = f" (was {display(previous[key])})"
        lines.append(f"  {key}={display(value)}{change}")
    return "\n".join(lines)


def _plan_launch(config: Config, project: str, milestone: str, mode: str,
                 abort: threading.Event | None) -> tuple[Path, RunState, str, list[PlanItem], dict | None]:
    settings = config.project(project)
    onboarding.require_approved(config, settings)
    _, items = _milestone_plan(config, project, milestone)
    branch = integration.branch_for(settings, milestone)
    directory = _project_dir(config, project) / branch.removeprefix(settings.integration_prefix)
    path = directory / "state.json"
    entry = integration.get(config, settings, branch, abort=abort)
    if entry and (entry.state == "closed" or entry.milestone != milestone):
        raise AutopilotError(f"{project}/{branch}: integration branch is closed or belongs to another milestone")
    previous = _read(path) if path.exists() else None
    if previous and (previous["project"], previous["milestone"]) != (project, milestone):
        raise AutopilotError(f"{path}: milestone directory already in use")
    for other in _project_dir(config, project).glob("*/state.json"):
        _check_abort(abort)
        data = _read(other)
        if _active(data) and _alive(data):
            raise AutopilotError(f"{project}: autopilot already running for {data['milestone']}")
    if mode == "restart" and (not previous or previous["status"] != "running" or (directory / "STOP").exists()):
        raise AutopilotError(f"{project}/{milestone}: run is no longer running")
    resume = mode in {"resume", "restart"} or (mode == "auto" and previous and previous["status"] != "completed")
    if resume:
        if not previous or previous["status"] not in {"running", "stopping", "stopped"}:
            raise AutopilotError(f"{project}/{milestone}: no stopped or dead run to resume")
        state = RunState(**previous)
        if state.branch != branch:
            raise AutopilotError(f"{path}: integration branch changed from {state.branch} to {branch}")
        state.status = "running"
        state.stop_reason = None
        if mode != "restart":
            state.restarts = 0
            state.quota_wait_s = 0
            if state.waiting and state.waiting["reason"] == "quota":
                until = datetime.fromisoformat(state.waiting["until"])
                state.quota_wait_s = max(0.0, (until - datetime.now().astimezone()).total_seconds())
            state.parked.clear()
            state.failed_ids.clear()
            state.budgets = current_budgets(config)
    else:
        now = _now()
        state = RunState(project, milestone, branch, "running", os.getpid(), None, now, now, None, None,
                         dict(tasks_submitted=0, tasks_merged=0, failures=0, planner_calls=0),
                         dict(worker_tokens=0, planner_tokens=0, planner_cost_usd=0.0),
                         current_budgets(config), base_branch=settings.base_branch)
    if mode == "restart":
        state.budgets.pop("auto_restart", None)
    old = previous["budgets"] if resume and previous else None
    return directory, state, "resumed" if resume else "started", items, old


def launch_preview(config: Config, project: str, milestone: str, mode: str, *,
                   preflight: bool = False) -> str:
    """Validate the launch without creating a run or recording budget changes."""
    _, state, _, items, old = _plan_launch(config, project, milestone, mode, None)
    if preflight:
        _preflight(config, state, items)
    return (f"{mode.capitalize()} autopilot for {project}/{milestone} on {state.branch}.\n"
            + budget_summary(config, old))


def _prepare(config: Config, project: str, milestone: str, mode: str,
             abort: threading.Event | None = None) -> tuple[Path, RunState, str]:
    directory, state, step, items, old = _plan_launch(config, project, milestone, mode, abort)
    _preflight(config, state, items, abort, mode in {"start", "resume"})
    directory.mkdir(parents=True, exist_ok=True)
    if old is not None and mode != "restart" and old != state.budgets:
        EventLog(directory / "events.jsonl", milestone).append(
            "autopilot", step="budgets", old=old, new=state.budgets,
        )
    return directory, state, step


def _begin(directory: Path, state: RunState, step: str, pid: int) -> None:
    if step != "auto_restarted" and (directory / "state.json").exists():
        (directory / "STOP").unlink(missing_ok=True)
    state.pid = pid
    state.pid_created = process_created(pid)
    _save(directory, state)
    EventLog(directory / "events.jsonl", state.milestone).append("autopilot", step=step)


def _reserve_restart(directory: Path, original: RunState, abort: threading.Event | None) -> int:
    # The project and branch locks exclude other starters during preflight.
    # Charge a completed attempt (including a real failure) only after that cancellable work.
    with _RunLock(directory / "state.lock", timeout=None, abort=abort) as lock:
        if not lock.acquired or _read(directory / "state.json")["updated"] != original.updated:
            raise AutopilotError(f"{directory}: restart interrupted or run changed")
        _check_abort(abort)
        original.restarts += 1
        _write(directory, original)
        return original.restarts


def _launch(config: Config, directory: Path, state: RunState, step: str) -> tuple[Path, RunState]:
    project, milestone = state.project, state.milestone
    if step == "auto_restarted" and (directory / "STOP").exists():
        raise AutopilotError(f"{project}/{milestone}: stop requested during preflight")
    try:
        with (directory / "autopilot.log").open("ab") as log:
            child = subprocess.Popen(
                [console_python(), "-m", "orch.cli", "--config", str(config.path.resolve()),
                 "_autopilot", project, milestone], stdin=subprocess.DEVNULL, stdout=log,
                stderr=log, **background_options(),
            )
    except OSError as exc:
        if step != "auto_restarted":
            _begin(directory, state, step, os.getpid())
            state.status, state.stop_reason = "stopped", "launch_error"
            _save(directory, state)
            events = EventLog(directory / "events.jsonl", milestone)
            events.append("autopilot", step="error", message=str(exc))
            events.append("autopilot", step="stopped", reason=state.stop_reason)
        raise AutopilotError(f"{directory}: cannot launch autopilot: {exc}") from exc
    _begin(directory, state, step, child.pid)
    return directory, state


def _restart_failure(directory: Path, milestone: str, exc: Exception) -> AutopilotError:
    EventLog(directory / "events.jsonl", milestone).append(
        "autopilot", step="auto_restart_failed", message=str(exc),
    )
    return AutopilotError(f"{directory}: automatic restart failed: {exc}")


def launch_background(config: Config, project: str, milestone: str, *,
                      resume: bool = False, restart_updated: str | None = None,
                      abort: threading.Event | None = None) -> tuple[Path, RunState]:
    with _ownership(config, project, abort=abort), _start_lock(config, project, milestone, abort) as lock:
        if not lock.acquired:
            raise AutopilotError(f"{project}/{milestone}: start interrupted")
        if restart_updated is None:
            mode = "resume" if resume else "start"
            return _launch(config, *_prepare(config, project, milestone, mode, abort))

        directory = run_directory(config, project, milestone)
        data = _read(directory / "state.json")
        if ((data["project"], data["milestone"], data["updated"]) != (project, milestone, restart_updated)
                or _alive(data) or _restart_block(config, directory, data, abort)):
            raise AutopilotError(f"{project}/{milestone}: run no longer eligible for restart")
        original = RunState(**data)
        try:
            _, state, _ = _prepare(config, project, milestone, "restart", abort)
        except Exception as exc:
            _reserve_restart(directory, original, abort)
            raise _restart_failure(directory, milestone, exc) from exc
        state.restarts = _reserve_restart(directory, original, abort)
        try:
            return _launch(config, directory, state, "auto_restarted")
        except Exception as exc:
            raise _restart_failure(directory, milestone, exc) from exc


def restart_dead_runs(config: Config, *, abort: threading.Event | None = None) -> None:
    """Run one server scan, serially, outside the scheduler thread."""
    current = _restart_settings(config.path, config.server.data_dir).read(report=True)
    if isinstance(current, str) or not current.autopilot.auto_restart:
        return
    config = current
    for path in sorted((config.server.data_dir / "autopilot").glob("*/*/state.json")):
        if abort is not None and abort.is_set():
            return
        try:
            data = _read(path)
            if not _active(data) or _alive(data) or _restart_block(config, path.parent, data, abort):
                continue
            launch_background(config, data["project"], data["milestone"], resume=True,
                              restart_updated=data["updated"], abort=abort)
        except (AutopilotError, ConfigError, integration.IntegrationError, LockError, KeyError, TypeError, OSError):
            # A competing owner can win the race. After reservation the
            # launcher records failures in this run's log. Keep scanning.
            continue


def _latest(record: TaskRecord, kind: str) -> dict:
    events = record.events.read({kind})
    return events[-1] if events else {}


def _review_state(record: TaskRecord) -> dict[str, Any]:
    return next((e for e in reversed(record.events.read({"state"}))
                 if e.get("to") == State.AWAITING_REVIEW.value), {})


def _rollback_failed(record: TaskRecord, failure: str) -> bool:
    entry = _latest(record, "state")
    if "rollback_failed" in entry:
        return bool(entry["rollback_failed"])
    # A pre-upgrade merge only recorded rollback failure in the error message.
    error = _latest(record, "error")
    return error.get("reason") == failure and "could not roll back" in error.get("message", "")


def _publish(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(text)
        # Publish a complete draft only if a human hasn't supplied one.
        if os.name == "nt":
            Path(temp.name).rename(path)
        else:
            os.link(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


class _Loop:
    def __init__(self, config: Config, directory: Path, state: RunState,
                 stop_event: threading.Event | None, sleep: Callable[[float], None],
                 launch: ops.Launch, planner_module: ModuleType, integration_module: ModuleType) -> None:
        self.config = config
        self.directory = directory
        self.state = state
        self.goal = ""
        self.remaining: set[str] = set()
        self.pending_events: dict[str, list[dict]] = {}
        self.store = TaskStore(config.server.data_dir)
        self.events = EventLog(directory / "events.jsonl", state.milestone)
        self.stop_event = stop_event
        self.abort = threading.Event()
        self.sleep = self.abort.wait if sleep is time.sleep else sleep
        self.launch = launch
        self.planner = planner_module
        self.integration = integration_module

    def save(self) -> None:
        _save(self.directory, self.state)

    def event(self, step: str, **fields: Any) -> None:
        task_id = self.state.current_task
        task_stop = (step == "stopped" and fields["reason"].partition(":")[0]
                     not in {"budget", "stop_requested", "interrupted", "baseline_failed", "parked", "max_failures"})
        mirror = task_id and (task_stop or step in {
            "spec_written", "submitted", "reviewed", "merged", "merge_failed", "task_failed",
        })
        if mirror:
            fields["event_id"] = uuid4().hex
        payload = dict(step=step, task_id=None if step == "baseline" else task_id, **fields)
        self.events.append("autopilot", **payload)
        if mirror and task_id is not None:
            self.pending_events.setdefault(task_id, []).append(payload)
            self.mirror_events(task_id)

    def mirror_events(self, task_id: str, *, replay: bool = False) -> None:
        if task_id not in self.pending_events or not self.store.exists(task_id):
            return
        record = self.store.load(task_id)
        if record.state == State.DRAFT:
            return  # Submission replaces the draft and its log.
        log = record.events
        seen = {e.get("event_id") for e in log.read({"autopilot"})} if replay else set()
        for payload in self.pending_events[task_id]:
            if payload["event_id"] not in seen:
                log.append("autopilot", **payload)
        del self.pending_events[task_id]

    def recover_events(self) -> None:
        # Replay the run log if a crash separated the two appends. A spec can
        # also spend several steps in this queue before submit creates its record.
        logged: set[str] = set()
        for event in self.events.read({"autopilot"}):
            if event.get("step") in {"started", "resumed"}:
                logged.clear()
            elif event.get("step") == "parked":
                logged.add(event["task_id"])
            if "event_id" in event:
                payload = {k: v for k, v in event.items() if k not in {"ts", "task", "type"}}
                self.pending_events.setdefault(event["task_id"], []).append(payload)
        # Parking saves the skip list before appending its run-only event.
        for task_id, reason in self.state.parked.items():
            if task_id not in logged:
                self.events.append("autopilot", step="parked", task_id=task_id, reason=reason)
        for task_id in list(self.pending_events):
            self.mirror_events(task_id, replay=True)

    def stop_requested(self) -> bool:
        return (self.state.status == "stopping" or self.abort.is_set() or (self.directory / "STOP").exists()
                or (self.stop_event is not None and self.stop_event.is_set()))

    def watch_stop(self, finished: threading.Event) -> None:
        while not finished.is_set():
            if self.stop_requested():
                self.abort.set()
                return
            finished.wait(1)

    def budget_hit(self, *, new_task: bool = False, spending: bool = False,
                   extra: planner.PlannerUsage | None = None) -> tuple[str, int | float] | None:
        state = self.state
        extra = extra or planner.PlannerUsage()
        state.usage["worker_tokens"] = sum(self.store.load(i).meta.get("tokens_billable", 0)
                                           for i in state.submitted_ids)
        limits = [("worker_token_budget", state.usage["worker_tokens"]),
                  ("planner_token_budget", state.usage["planner_tokens"] + extra.tokens_in + extra.tokens_out),
                  ("planner_cost_budget_usd", state.usage["planner_cost_usd"] + (extra.cost_usd or 0.0))]
        if new_task:
            limits.append(("max_tasks", state.counters["tasks_submitted"]))
        for name, used in limits:
            budget = state.budgets[name]
            if budget is not None and (used > budget or ((new_task or spending) and used == budget)):
                return name, used
        return None

    def checkpoint(self, *, new_task: bool = False, spending: bool = False) -> None:
        hit = self.budget_hit(new_task=new_task, spending=spending)
        if self.stop_requested():
            raise _Stop("stop_requested")
        if hit:
            name, used = hit
            self.event("budget", name=name, used=used, limit=self.state.budgets[name])
            raise _Stop(f"budget:{name}")

    def missing_cost(self, usage: planner.PlannerUsage) -> bool:
        return usage.cost_usd is None and self.state.budgets["planner_cost_budget_usd"] is not None

    def can_retry(self, usage: planner.PlannerUsage) -> bool:
        return (not self.stop_requested() and not self.missing_cost(usage)
                and self.budget_hit(spending=True, extra=usage) is None)

    def account(self, usage: planner.PlannerUsage) -> None:
        self.state.usage["planner_tokens"] += usage.tokens_in + usage.tokens_out
        if usage.cost_usd is not None:
            self.state.usage["planner_cost_usd"] += usage.cost_usd
        else:
            if usage.partial_cost_usd is not None:
                self.state.usage["planner_cost_usd"] += usage.partial_cost_usd
            self.state.usage["unpriced_planner_calls"] = self.state.usage.get("unpriced_planner_calls", 0) + 1
        self.save()

    def wait_for_retry(self) -> None:
        waiting = self.state.waiting
        if waiting is None:
            return
        until = datetime.fromisoformat(waiting["until"])
        remaining = (until - datetime.now().astimezone()).total_seconds()
        if remaining > 0:
            # The default sleep is abort.wait, woken by watch_stop within a second.
            self.sleep(remaining)
        self.checkpoint(spending=True)
        self.state.waiting = None

    def planner_call(self, call: Callable[[], _Answer]) -> _Answer:
        state = self.state
        limits = self.config.limits
        quota_attempt = 0
        if state.waiting:
            if state.waiting["reason"] == "quota":
                quota_attempt = state.waiting["attempt"]
            else:
                state.unavailable_attempts = state.waiting["attempt"]
        while True:
            self.checkpoint(spending=True)
            self.wait_for_retry()
            state.counters["planner_calls"] += 1
            self.save()
            try:
                answer = call()
                if self.missing_cost(answer.usage):
                    raise planner.PlannerError(_NO_COST, answer.usage)
            except planner.PlannerError as exc:
                self.account(exc.usage)
                if self.stop_requested():
                    raise _Stop("stop_requested") from exc
                if exc.kind == "other":
                    raise
                if self.missing_cost(exc.usage):
                    raise planner.PlannerError(_NO_COST, exc.usage) from exc
                self.checkpoint(spending=True)
                if exc.kind == "budget":
                    raise
                now = datetime.now().astimezone()
                if exc.kind == "unavailable":
                    if state.unavailable_attempts >= limits.unavailable_retries:
                        raise
                    state.unavailable_attempts += 1
                    attempt = state.unavailable_attempts
                    backoffs = limits.unavailable_backoff_s
                    until = now + timedelta(seconds=backoffs[min(attempt - 1, len(backoffs) - 1)])
                else:
                    default = now + timedelta(minutes=limits.quota_default_wait_min)
                    until = exc.reset_at + timedelta(seconds=limits.quota_margin_s) if exc.reset_at else default
                    if until <= now:
                        # A stale reset can justify one immediate retry per planner call.
                        until = default if quota_attempt else now
                    delay = (until - now).total_seconds()
                    if state.quota_wait_s + delay > limits.quota_max_wait_h * 3600:
                        raise
                    # Reserve once. A resumed wait keeps this deadline and reservation.
                    state.quota_wait_s += delay
                    quota_attempt += 1
                    attempt = quota_attempt
                state.waiting = dict(reason=exc.kind, until=until.isoformat(), attempt=attempt)
                self.save()
                self.event("waiting", **state.waiting)
            else:
                state.unavailable_attempts = 0
                return answer

    def park(self, task_id: str, reason: str, *, failed: bool = False) -> None:
        state = self.state
        if failed:
            state.failed_ids[task_id] = reason
        if not failed and reason == "review_rounds" and state.pending_planner:
            # Another task can now use pending_planner. Preserve this decision
            # for the same review cycle if the person raises the limit.
            state.parked_reviews[task_id] = state.pending_planner
        state.pending_planner = {}
        state.pending_action = None
        state.waiting_state = None
        state.waiting = None
        state.unavailable_attempts = 0
        state.current_task = None
        state.parked[task_id] = reason
        state.counters["failures"] = len(self.failures())
        self.save()
        self.events.append("autopilot", step="parked", task_id=task_id, reason=reason)

    def failures(self) -> list[str]:
        return [task for task, reason in self.state.parked.items()
                if reason != "dependency_merge" and (reason != "abandoned" or task in self.state.failed_ids)
                and not (self.store.exists(task) and self.store.load(task).state == State.APPROVED)]

    def valid_approval(self, record: TaskRecord) -> bool:
        repo = record.meta.get("repo")
        return (record.meta["project"] == self.state.project and record.meta.get("base_branch") == self.state.branch
                and (not repo or Path(repo).resolve() == self.config.project(self.state.project).repo.resolve())
                and integration.human_approval(record) is not None
                and record.spec().milestone in (None, self.state.milestone))

    def select(self) -> PlanItem | None:
        state = self.state
        self.goal, items = _milestone_plan(self.config, state.project, state.milestone)
        ids = {i.id for i in items}
        relevant = ids | {d for i in items for d in i.depends_on}
        records = {i: self.store.load(i) for i in sorted(relevant) if self.store.exists(i)}
        project = self.config.project(state.project)
        merged = {task_id for task_id, record in records.items()
                  if integration.contained(project, record, f"refs/heads/{state.branch}")}
        for task_id, record in records.items():
            if task_id not in ids or task_id in merged:
                continue
            if (record.meta["project"] != state.project
                    or (record.state == State.APPROVED and not self.valid_approval(record))):
                state.current_task = task_id
                raise _Stop(f"foreign_state:{task_id}")
            if record.state == State.MERGED:
                state.current_task = task_id
                commit = integration.merged_commit(project, record)
                raise _Stop(f"foreign_state:{task_id}", message=(
                    f"{state.branch} does not contain commit {commit} for {task_id}" if commit
                    else f"{task_id} has no recorded commit to check against {state.branch}"))
        # A person may have resolved and merged a parked task during other work.
        for task_id in merged:
            state.parked.pop(task_id, None)
            state.failed_ids.pop(task_id, None)
            state.parked_reviews.pop(task_id, None)
        failures = self.failures()
        state.counters["failures"] = len(failures)
        limit = state.budgets["max_failures"]
        if limit is not None and len(failures) >= limit:
            raise _Stop("max_failures:" + ",".join(failures))
        self.remaining = ids - merged
        if not self.remaining:
            state.parked.clear()
            state.failed_ids.clear()
            state.counters["failures"] = 0
            return None
        # Keep the summary in plan order, independent of the scheduling sort.
        parked = [item.id for item in items if item.id in state.parked]
        excluded = set(parked)
        if parked:
            children: dict[str, list[str]] = {}
            for item in items:
                for dep in item.depends_on:
                    children.setdefault(dep, []).append(item.id)
            queue = parked.copy()
            while queue:
                for child in children.get(queue.pop(), []):
                    if child not in excluded:
                        excluded.add(child)
                        queue.append(child)
        external: list[str] = []
        blocked: list[str] = []
        ready: list[PlanItem] = []
        for item in sorted(items, key=lambda i: (i.start or date.max, i.id)):
            if item.id in merged or item.id in excluded:
                continue
            missing = [d for d in item.depends_on if d not in merged]
            if not missing:
                ready.append(item)
            elif all(d not in ids for d in missing):
                external.extend(missing)
            else:
                blocked.extend(missing)
        if ready:
            # A person may have reopened a task while the run was stopped.
            # Let its driver finish before submitting more work.
            for item in ready:
                candidate = records.get(item.id)
                if candidate and candidate.state in RUNNING_STATES | WAITING_STATES:
                    return item
            return next((i for i in ready if i.id == state.current_task), ready[0])
        state.current_task = None
        if external:
            self.block(external, message=f"not in {state.branch}")
        if parked:
            raise _Stop("parked:" + ",".join(parked))
        if blocked:
            self.block(blocked)
        return None

    def block(self, ids: list[str], **fields: str) -> None:
        ids = list(dict.fromkeys(ids))
        self.event("blocked", dependencies=ids, **fields)
        raise _Stop("blocked:" + ",".join(ids))

    def finish_action(self, action: str, task_id: str, **fields: Any) -> None:
        state = self.state
        if action == "submitted":
            if task_id in state.submitted_ids:
                state.pending_action = None
                self.save()
                return
            state.submitted_ids.append(task_id)
        elif action == "merged" and not fields.get("recovered"):
            # A transaction recovered at startup predates this restart.
            state.restarts = 0
        if action == "merged":
            # pending_action and the old counter survive a crash during either
            # append. recover_events replays any missing mirror first.
            if not any(e.get("step") == action and e.get("task_id") == task_id
                       and e.get("commit") == fields["commit"] for e in self.events.read({"autopilot"})):
                self.event(action, **fields)
        state.counters["tasks_" + action] += 1
        state.pending_action = None
        self.save()
        if action != "merged":
            self.event(action, **fields)

    def recover_action(self) -> None:
        state = self.state
        action, task_id = state.pending_action, state.current_task
        if not action or not task_id:
            return
        if self.store.exists(task_id):
            record = self.store.load(task_id)
            if action == "submitted":
                done = record.state != State.DRAFT and any(
                    e.get("action") == "submit" and e.get("by") == "autopilot"
                    for e in record.events.read({"human"})
                )
            else:
                if record.state == State.FAILED:
                    entry = _latest(record, "state")
                    if entry.get("to") != State.FAILED.value:
                        raise integration.IntegrationError(f"{task_id}: cannot confirm merge failure")
                    failure = entry.get("reason")
                    if failure in _MERGE_FAILURES:
                        self.merge_failed(record, failure, recovered=True)
                        return
                done = (record.state == State.MERGED and record.meta.get("base_branch") == state.branch
                        and (record.meta.get("integration_branch") == state.branch
                             or _latest(record, "merge").get("by") == "autopilot"))
            if done:
                if action == "merged":
                    self.finish_action(action, task_id, recovered=True, branch=state.branch,
                                       commit=record.meta["merge_commit"])
                else:
                    self.finish_action(action, task_id, recovered=True)
                return
        state.pending_action = None
        self.save()

    def submit(self, item: PlanItem) -> None:
        state = self.state
        self.checkpoint(new_task=True)
        path = planner.spec_path(self.config, state.project, item.id)
        if not path.is_file():
            pending = state.pending_planner
            if pending.get("task") == item.id and "spec" in pending:
                text = pending["spec"]
            else:
                draft: planner.SpecDraft = self.planner_call(lambda: self.planner.write_spec(
                    self.config, state.project, item.id, title=item.title or item.id,
                    milestone=state.milestone, depends_on=item.depends_on, base_branch=state.branch,
                    goal=self.goal, abort=self.abort, can_retry=self.can_retry,
                ))
                text = draft.text
                state.pending_planner = {"task": item.id, "spec": text}
                self.account(draft.usage)
            try:
                _publish(path, text)
            except FileExistsError:
                pass
            else:
                self.event("spec_written", path=str(path))
        state.pending_planner.clear()
        spec = parse_task(path)
        if (spec.project, spec.id) != (state.project, item.id):
            raise AutopilotError(f"{path}: expected {state.project}/{item.id}")
        self.checkpoint(new_task=True)
        profile = resolve_profile(self.config, spec.tags, spec.profile)
        worker = get_worker(self.config, profile)
        block = check_worker_quota(self.config, worker, item.id, datetime.now, self.abort)
        self.checkpoint(new_task=True)
        now = datetime.now().astimezone()
        if block and block.until - now > timedelta(hours=self.config.limits.quota_max_wait_h):
            reset = block.until - timedelta(seconds=self.config.limits.quota_margin_s)
            raise _Stop(f"worker_quota:{worker.name}",
                        message=f"{worker.name} quota is expected to reset at {reset.isoformat()}. "
                                f"Resume after {block.until.isoformat()} to allow for the safety margin.")
        state.pending_action = "submitted"
        self.save()
        ops.submit(self.config, self.store, path, base_branch=state.branch, by="autopilot", launch=self.launch)
        override = spec.base_branch if spec.base_branch != state.branch else None
        self.finish_action("submitted", item.id, base_branch=state.branch, overridden_base_branch=override)

    def review(self, record: TaskRecord) -> None:
        if record.meta.get("base_branch") != self.state.branch:
            raise _Stop(f"foreign_state:{record.id}")
        # Applying a request for changes can launch the next worker immediately.
        # Tie a saved decision to its review cycle so a restart cannot replay it
        # against a subsequent revision of the task.
        cycle = [record.id, record.round, record.meta.get("review_rounds", 0)]
        saved = self.state.parked_reviews.get(record.id)
        if (saved and saved.get("cycle") == cycle
                and record.meta.get("review_rounds", 0) >= self.config.limits.max_review_rounds):
            self.park(record.id, "review_rounds")
            return
        pending = self.state.parked_reviews.pop(record.id, self.state.pending_planner)
        if pending.get("cycle") == cycle:
            self.state.pending_planner = pending
            review = planner.PlannerReview(**pending["review"], usage=planner.PlannerUsage(**pending["usage"]))
        else:
            review = self.planner_call(lambda: self.planner.review_task(
                self.config, self.store, record.id, abort=self.abort, can_retry=self.can_retry,
            ))
            self.state.pending_planner = {
                "cycle": cycle, "usage": asdict(review.usage),
                "review": dict(verdict=review.verdict, comments=review.comments, notes=review.notes,
                               categories=review.categories, lesson=review.lesson, open_issues=review.open_issues,
                               carried=review.carried),
            }
            self.account(review.usage)
        self.checkpoint(spending=review.verdict == "changes_requested")
        entry = _review_state(record)
        if entry.get("reason") == "audit_violation":
            self.park(record.id, "audit_violation")
            return
        try:
            self.planner.apply_review(self.config, self.store, record.id, review, launch=self.launch)
        except StoreError as exc:
            if "max_review_rounds" in str(exc):
                self.park(record.id, "review_rounds")
                return
            raise
        self.state.pending_planner.clear()
        self.save()
        self.event("reviewed", verdict=review.verdict, over_budget=entry.get("over_budget") is True)

    def merge_failed(self, record: TaskRecord, failure: str | None, *, recovered: bool = False) -> None:
        self.event("merge_failed", reason=failure, recovered=recovered)
        if failure is not None and failure in {"audit_violation", "dependency_merge"}:
            self.park(record.id, failure, failed=False)
            return
        if failure is None or failure not in _MERGE_FAILURES:
            raise integration.IntegrationError(f"{record.id}: unexpected merge failure {failure}")
        if _rollback_failed(record, failure):
            self.state.pending_action = None
            raise _Stop(f"{failure}:{record.id}")
        self.park(record.id, failure, failed=self.store.load(record.id).state == State.FAILED)

    def merge(self, record: TaskRecord) -> None:
        state = self.state
        if record.state == State.APPROVED:
            if not self.valid_approval(record):
                raise _Stop(f"foreign_state:{record.id}")
        elif record.meta.get("base_branch") != state.branch or _latest(record, "review").get("verdict") != "pass":
            raise integration.IntegrationError(f"{record.id}: expected a passing review on {state.branch}")
        state.pending_action = "merged"
        self.save()
        try:
            result = self.integration.merge_task(self.config, self.store, record.id, by="autopilot",
                                                 reuse=bool(self.remaining - {record.id}))
        except ops.OpsError:
            # Approval can discover a changed dependency before touching the
            # integration branch. Other operational errors still stop the run.
            current = self.store.load(record.id)
            if current.state != State.FAILED or _latest(current, "state").get("reason") != "dependency_change":
                raise
            self.park(record.id, "dependency_change", failed=True)
            return
        if not result.ok:
            self.merge_failed(record, result.failure)
            return
        self.finish_action("merged", record.id, branch=state.branch, commit=result.merge_commit)

    def step(self, item: PlanItem) -> None:
        state = self.state
        if state.current_task != item.id:
            state.waiting_state = None
            state.waiting = None
            state.unavailable_attempts = 0
        state.current_task = item.id
        self.save()
        record = self.store.load(item.id) if self.store.exists(item.id) else None
        if record is None or record.state == State.DRAFT:
            self.submit(item)
            return
        if record.state != State.AWAITING_REVIEW:
            state.parked_reviews.pop(item.id, None)
        if record.state == State.AWAITING_REVIEW:
            if _review_state(record).get("reason") == "audit_violation":
                self.park(item.id, "audit_violation")
                return
            if not driver_alive(record):
                state.waiting_state = None
                self.review(record)
                return
        if record.state in {State.AWAITING_HUMAN, State.APPROVED}:
            self.merge(record)
        elif record.state == State.FAILED:
            failure = _latest(record, "state").get("reason") or "unknown"
            if failure in _MERGE_FAILURES and _rollback_failed(record, failure):
                raise _Stop(f"{failure}:{record.id}")
            self.park(item.id, failure, failed=True)
        elif record.state == State.ABANDONED:
            self.park(item.id, "abandoned")
        elif record.state != State.MERGED:
            if state.waiting_state != record.state.value:
                self.event("waiting", state=record.state.value)
                state.waiting_state = record.state.value
                self.save()
            self.sleep(self.config.autopilot.poll_interval_s)
            self.checkpoint()
            current = self.store.load(item.id)
            if (current.state == State.REVIEW_PASSED
                    or (current.state in WAITING_STATES | RUNNING_STATES and not driver_alive(current))):
                schedule(self.config, self.store, self.launch)

    def complete(self) -> None:
        state = self.state
        state.current_task = None
        with integration.final_check(self.config, state.project, state.branch, self.directory / "final",
                                     abort=self.abort) as (tip, result):
            if result is not None:
                self.event("final_check", **asdict(result))
            self.checkpoint()
            if result and not result.ok:
                raise _Stop(f"final_check_failed:{result.check}")
            state.pending_planner.clear()
            state.parked_reviews.clear()
            state.waiting_state = None
            state.waiting = None
            state.unavailable_attempts = 0
            state.stop_reason = "completed"
            state.status = "completed"
            integration.assert_checked(self.config, state.project, state.branch, tip)
            self.save()

    def execute(self) -> RunState:
        state = self.state
        reason = "interrupted"
        details: dict[str, str] = {}
        finished = threading.Event()
        watcher = threading.Thread(target=self.watch_stop, args=(finished,), name="autopilot-stop")
        watcher.start()
        try:
            self.recover_events()
            if self.stop_requested():
                raise _Stop("stop_requested")
            branch = self.integration.create(self.config, state.project, state.milestone, by="autopilot")
            if branch.branch != state.branch or branch.milestone != state.milestone:
                raise integration.IntegrationError(f"{state.branch}: milestone registration mismatch")
            integration.recover(self.config, self.store, state.project, state.branch)
            self.recover_action()
            self.event("branch_ready", branch=branch.branch)
            self.checkpoint()
            baseline = self.integration.verify_baseline(
                self.config, state.project, state.branch, self.directory / "baseline", abort=self.abort,
            )
            self.event("baseline", **asdict(baseline))
            if self.stop_requested():
                raise _Stop("stop_requested")
            if not baseline.ok:
                raise _Stop(f"baseline_failed:{baseline.check}")
            while True:
                self.checkpoint()
                item = self.select()
                if item is None:
                    self.complete()
                    reason = "completed"
                    break
                self.step(item)
        except _Stop as exc:
            reason = str(exc)
            if exc.message:
                details["message"] = exc.message
        except planner.PlannerError as exc:
            kind = "reviewer_quota" if isinstance(exc, planner.ReviewerQuotaError) else "planner_error"
            reason = f"{kind}:{state.current_task}"
            self.event("error", reason=reason, message=str(exc), kind=exc.kind,
                       reset_at=exc.reset_at.isoformat() if exc.reset_at else None,
                       retries=state.unavailable_attempts, quota_wait_s=state.quota_wait_s)
        except onboarding.CommandsNotApproved as exc:
            reason = "commands_not_approved"
            self.event("error", reason=reason, message=str(exc), stale_config=exc.stale_config)
        except integration.IntegrationError as exc:
            reason = "integration_error:" + (state.current_task or state.milestone)
            self.event("error", reason=reason, message=str(exc))
        except Exception as exc:
            reason = "error:" + (state.current_task or state.milestone)
            self.event("error", reason=reason, message=str(exc))
        finally:
            finished.set()
            watcher.join()
            if reason != "completed":
                if state.waiting is None:
                    state.unavailable_attempts = 0
                state.stop_reason = reason
                state.status = "stopped"
                self.save()
            self.event(state.status, reason=reason, task_left_running=self.task_left_running(), **details)
        return state

    def task_left_running(self) -> bool | None:
        task_id = self.state.current_task
        if not task_id or not self.store.exists(task_id):
            return False
        try:
            return self.store.load(task_id).state in RUNNING_STATES | WAITING_STATES
        except (StoreError, ValueError):
            return None


def run(config: Config, project: str, milestone: str, *, stop_event: threading.Event | None = None,
        sleep: Callable[[float], None] = time.sleep, launch: ops.Launch | None = None,
        planner_module: ModuleType = planner, integration_module: ModuleType = integration,
        mode: str = "auto") -> RunState:
    """Start or continue the milestone under the project lock, including all waits."""
    with _ownership(config, project, handoff=mode == "handoff"):
        if mode == "handoff":
            onboarding.require_approved(config, config.project(project))
            # On Windows a venv redirector may be the pid returned by Popen.
            owners = {os.getpid(), os.getppid()}
            for path in _project_dir(config, project).glob("*/state.json"):
                data = _read(path)
                if ((data["project"], data["milestone"]) == (project, milestone) and _active(data)
                        and data["pid"] in owners and _alive(data)):
                    directory = path.parent
                    state = RunState(**data)
                    break
            else:
                raise AutopilotError(f"{project}/{milestone}: invalid background launch owner")
            state.pid = os.getpid()
            state.pid_created = process_created(state.pid)
            _save(directory, state)
        else:
            with _start_lock(config, project, milestone):
                directory, state, step = _prepare(config, project, milestone, mode)
                _begin(directory, state, step, os.getpid())
        worker = launch if launch is not None else lambda record: launch_driver(config, record)
        return _Loop(config, directory, state, stop_event, sleep, worker,
                     planner_module, integration_module).execute()
