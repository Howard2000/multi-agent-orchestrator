"""Bounded background-driver scheduling without a resident daemon."""

from collections import Counter
from collections.abc import Callable
from datetime import datetime
import logging
import os  # noqa: F401
from pathlib import Path

import psutil

from orch.config import Config
from orch.proc import command_digest
from orch.locks import FileLock, LockError
from orch.quota import worker_block
from orch.states import State
from orch.store import TaskRecord, TaskStore
from orch.taskspec import TaskSpecError


RUNNING_STATES = {State.PREPARING, State.CODING, State.CHECKING, State.BUILDING, State.TESTING,
                  State.FIXING, State.AUTO_REVIEW}
WAITING_STATES = {State.QUEUED, State.CHANGES_REQUESTED}


SchedulerError = LockError


def driver_alive(record: TaskRecord, *, ignore_pid: int | None = None) -> bool:
    pid = record.meta.get("pid")
    if not pid or pid == ignore_pid:
        return False
    try:
        if not psutil.pid_exists(pid):
            return False
        process = psutil.Process(pid)
        created = record.meta.get("pid_created")
        if created is not None and abs(process.create_time() - created) > 1:
            return False
        command = process.cmdline()
        if foreground := record.meta.get("foreground_command"):
            return command_digest(command) == foreground
        return "_drive" in command and record.id in command
    except psutil.AccessDenied:
        return True
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return False


def active_drivers(store: TaskStore, *, ignore_pid: int | None = None) -> list[TaskRecord]:
    return [record for record in store.list() if driver_alive(record, ignore_pid=ignore_pid)]


def runnable(store: TaskStore, *, ignore_pid: int | None = None) -> list[TaskRecord]:
    records = store.list()
    states = {record.id: record.state for record in records}
    waiting: list[TaskRecord] = []
    for record in records:
        if record.state not in WAITING_STATES or driver_alive(record, ignore_pid=ignore_pid):
            continue
        try:
            # `submit --ignore-deps` records the override; honour it here too.
            dependencies = [] if record.meta.get("ignore_deps") else record.spec().depends_on
        except (TaskSpecError, OSError, UnicodeError):
            continue
        if all(states.get(task_id) == State.MERGED for task_id in dependencies):
            waiting.append(record)

    def entered(record: TaskRecord) -> tuple[datetime, str]:
        timestamp = next((event["ts"] for event in reversed(record.events.read({"state"}))
                          if event.get("to") == record.state.value), record.meta["updated"])
        return datetime.fromisoformat(timestamp), record.id

    return sorted(waiting, key=entered)


def schedule(config: Config, store: TaskStore, launch: Callable[[TaskRecord], int], *,
             ignore_pid: int | None = None) -> list[str]:
    from orch.recovery import detect_manual_merges, reconcile

    launched: list[str] = []
    with SchedulerLock(config.server.data_dir) as lock:
        if not lock.acquired:
            logging.getLogger(__name__).warning("Scheduling timed out waiting for %s", lock.path)
            return launched
        reconcile(config, store, ignore_pid=ignore_pid)
        detect_manual_merges(config, store)
        active = active_drivers(store, ignore_pid=ignore_pid)
        live = Counter(record.meta["project"] for record in active)
        free = config.limits.max_parallel_workers - len(active)
        if free <= 0:
            return launched
        for record in runnable(store, ignore_pid=ignore_pid):
            if len(launched) >= free:
                break
            profile_name = record.meta.get("profile")
            profile = config.profiles.get(profile_name) if isinstance(profile_name, str) else None
            if profile and worker_block(config.server.data_dir, profile.worker, datetime.now().astimezone()):
                continue
            project_name = record.meta["project"]
            project = config.projects.get(project_name)
            if (project is not None and project.max_parallel_tasks is not None
                    and live[project_name] >= project.max_parallel_tasks):
                continue
            try:
                launch(record)
            except Exception as exc:
                record.events.append("error", message=str(exc))
                continue
            launched.append(record.id)
            live[project_name] += 1
    return launched


class SchedulerLock(FileLock):
    """Serialize scheduling passes, recovering locks left by dead processes."""

    def __init__(self, data_dir: Path, *, timeout: float | None = 5.0) -> None:
        super().__init__(data_dir / "scheduler.lock", timeout=timeout)
