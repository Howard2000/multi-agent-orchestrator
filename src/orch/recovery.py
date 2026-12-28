"""Recover tasks left running after their driver exits."""

import logging
from pathlib import Path
import time

import psutil

from orch import ops, proc, scheduler
from orch.config import Config
from orch.pipeline import build_report, reopen_task
from orch.states import State
from orch.store import StoreError, TaskRecord, TaskStore
from orch.worktree import WorktreeError, git


_last_merge_check: dict[Path, float] = {}


def _migrate_unmerged(record: TaskRecord, base: str) -> None:
    """Correct a legacy approval without opening a transition out of merged."""
    record.update(state=State.APPROVED.value, base_branch=base, r06_migrated=True)
    record.events.append("state", round=record.round, migrated=True,
                         **{"from": State.MERGED.value, "to": State.APPROVED.value})


def detect_manual_merges(config: Config, store: TaskStore) -> None:
    """Check approved commits against local base refs under the scheduler lock."""
    for record in store.list():
        try:
            _detect_manual_merge(config, record)
        except (WorktreeError, OSError, StoreError, psutil.Error) as exc:
            logging.getLogger(__name__).warning("%s: merge detection failed: %s", record.id, exc)


def _detect_manual_merge(config: Config, record: TaskRecord) -> None:
    meta = record.meta
    if meta.get("integrating") is not None:
        return
    migrate = (record.state == State.MERGED and meta.get("merged") is False
               and not meta.get("manual") and meta.get("merged_via") != "manual"
               and not meta.get("r06_migrated"))
    if not migrate and record.state != State.APPROVED:
        _last_merge_check.pop(record.dir, None)
        return
    commit = meta.get("commit")
    if migrate and not commit:
        record.update(r06_migrated=True)
        return
    now = time.monotonic()
    last = _last_merge_check.get(record.dir)
    if last is not None and now - last < 60:
        return
    _last_merge_check[record.dir] = now
    project = config.projects.get(meta["project"])
    if project is None or not (commit or meta.get("branch")):
        return
    base = meta.get("base_branch", project.base_branch)
    ref = commit or f"refs/heads/{meta['branch']}"
    tip = git(["rev-parse", "--verify", f"refs/heads/{base}"], project.repo).strip()
    if not commit:
        ref = git(["rev-parse", "--verify", ref], project.repo).strip()
    # Empty iff ref is reachable from tip. Git errors (e.g. a missing
    # object or an unavailable repo) must not demote a legacy task.
    outside_base = git(["rev-list", "-1", ref, f"^{tip}", "--"], project.repo)
    if outside_base:
        if not migrate:
            return
        _migrate_unmerged(record, base)
    else:
        # A detected merge was done by hand somewhere; orch cannot know where, and the
        # base's current checkout (if any) says nothing about it — record no directory.
        target = None
        fields = {"migrated": True} if migrate else {}
        record.update(commit=ref, merged=True, merged_via="detected", merge_commit=tip, merge_dir=target,
                      base_branch=base, **({"r06_migrated": True} if migrate else {}))
        if not migrate:
            record.transition(State.MERGED, merged=True, merged_via="detected")
        record.events.append("merge", by="auto", method="detected", merge_dir=target,
                             commit=tip, base=base, source="detected", **fields)
        _last_merge_check.pop(record.dir, None)
    try:
        (record.dir / "report.md").write_text(build_report(record), encoding="utf-8")
    except OSError as exc:
        record.events.append("error", message=str(exc))


def _driver_gone(record: TaskRecord, ignore_pid: int | None) -> bool:
    lost_rework = (record.state == State.CHANGES_REQUESTED
                   or (record.state == State.QUEUED and record.meta.get("resume_mode") == "rework"))
    return ((record.state in scheduler.RUNNING_STATES or (lost_rework and bool(record.meta.get("pid"))))
            and not (record.dir / "driver.launch").exists()
            and not scheduler.driver_alive(record, ignore_pid=ignore_pid))


def reconcile(config: Config, store: TaskStore, *, ignore_pid: int | None = None,
              failed: set[str] | None = None) -> list[str]:
    """Recover dead drivers under the scheduler lock and flag incomplete recoveries for this pass."""
    changed: list[str] = []
    for record in store.list():
        try:
            if record.state in scheduler.WAITING_STATES and not scheduler.matches_config(config, record):
                continue
            if _reconcile_task(config, store, record, ignore_pid):
                changed.append(record.id)
        except (OSError, StoreError, psutil.Error) as exc:
            logging.getLogger(__name__).warning("%s: recovery failed: %s", record.id, exc)
            if failed is not None:
                failed.add(record.id)
    return changed


def _reconcile_task(config: Config, store: TaskStore, record: TaskRecord, ignore_pid: int | None) -> bool:
    if record.state == State.REVIEW_PASSED:
        reviews = record.events.read({"review"})
        if not reviews or reviews[-1].get("verdict") != "pass":
            return False
        record.transition(State.AWAITING_HUMAN)
        try:
            (record.dir / "report.md").write_text(ops.task_report(record), encoding="utf-8")
        except OSError as exc:
            record.events.append("error", message=str(exc))
        return True
    if not _driver_gone(record, ignore_pid):
        return False
    killed = []
    survivors = []
    for child in record.meta.get("children", []):
        pid, created = child.get("pid"), child.get("created")
        if child.get("role") == "prepare" and pid:
            # Never compare the installation snapshot while its writer may still be alive.
            owned = created is not None and proc.process_created(pid) == created
            try:
                proc.stop_tree(pid, created=created)
            except proc.ProcError as exc:
                survivors.append(str(exc))
                continue
            if owned:
                killed.append(pid)
        elif pid and created is not None and proc.kill_tree(pid, created=created):
            killed.append(pid)

    record = store.load(record.id)
    if not _driver_gone(record, ignore_pid):
        return False
    updates: dict[str, object] = dict(pid=None, pid_created=None, foreground_command=None)
    if record.state == State.CHANGES_REQUESTED:
        updates["review_pending"] = True
    if survivors:
        record.events.append("error", round=record.round, reason="process_left", message="; ".join(survivors))
        record.transition(State.FAILED, reason="process_left", meta_updates=updates)
        return True

    updates["children"] = []
    record.events.append("error", reason="driver_died", pid=record.meta.get("pid"),
                         state=record.state.value, killed=killed)
    attempts = record.meta.get("driver_recoveries", 0)
    worktree = record.meta.get("worktree")
    retry = attempts < config.limits.auto_recover_driver and worktree and Path(worktree).is_dir()
    if retry:
        updates["driver_recoveries"] = attempts + 1
    if retry and record.state == State.CHANGES_REQUESTED:
        record.update(**updates)
        record.events.append("recovery", round=record.round, action="retry_rework",
                             reason="driver_died", attempt=attempts + 1)
    else:
        record.transition(State.FAILED, reason="driver_died", meta_updates=updates)
        if retry:
            reopen_task(record, reason="driver_died", by="auto")
    return True
