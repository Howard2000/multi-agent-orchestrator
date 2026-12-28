"""Foreground execution of one task through coding, validation, and repair."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import logging
import os
from pathlib import Path, PureWindowsPath
import threading
import time
from typing import Any
from urllib.parse import quote

import psutil

from orch import onboarding, open_issues, prepare, proc, verified
from orch.audit_rules import kill_by_name
from orch.workers import Worker, WorkerTurn, check_worker_quota, get_worker
from orch.config import CHECK_NAME, CheckSpec, CodexConfig, Config, ConfigError, Profile, Project, escalate, resolve_profile
from orch.doctor import load_capabilities, run_sandbox_preflight, sandbox_repair_hint
from orch.events import TurnUsage
from orch.locks import FileLock, test_lock_path
from orch.proc import command_digest, process_created
from orch.prompts import dependency_rule, fix_prompt, initial_prompt, review_prompt
from orch.quota import block_worker, clear_worker
from orch.runner import (
    CheckResult, check_groups, check_status, expand, format_issues, log_tail, run_check, run_with_retry, split_command,
)
from orch.scheduler import SchedulerLock
from orch.states import State, TERMINAL
from orch.store import StoreError, TaskRecord, TaskStore
from orch.taskspec import TaskSpec, TaskSpecError, parse_task
from orch.worktree import (
    ORCH_TMP, Snapshot, Worktree, WorktreeError, audit, commit_tree, create_worktree, diff, in_place, merge_dir,
    glob_match, open_worktree, snapshot, undo_approval, verify_base_branch, verify_branch_name,
)


_RESUME_QUOTA_PROMPT = (
    "Your previous turn stopped because the model provider's usage quota was exhausted. The quota has "
    "refreshed; continue the task from where you stopped and inspect the current changes first."
)
_RESUME_UNAVAILABLE_PROMPT = (
    "Your previous turn was interrupted by a model service error. Continue the task from where you "
    "stopped; inspect the current changes first."
)


def resolve_validation_mode(config: Config, project: Project, worker: str) -> str:
    """Resolve auto against the saved capabilities for the initial worker."""
    if project.validation != "auto":
        return project.validation
    report = load_capabilities(config, project.name)
    if report is not None and report.get("worker") == worker:
        if project.supports_sandbox_validation(report["capabilities"]):
            return "agent+verify"
    return "orchestrator"


@dataclass
class RunOptions:
    profile: str | None = None
    abort: threading.Event | None = None


def _exception(record: TaskRecord, exc: Exception, **state_fields: Any) -> None:
    # "type" is reserved for the event envelope.
    reason = str(exc)
    details: dict[str, Any] = {}
    if isinstance(exc, onboarding.CommandsNotApproved):
        reason = "commands_not_approved"
        details.update(reason=reason, stale_config=exc.stale_config)
    record.events.append("error", round=record.round, error_type=type(exc).__name__, message=str(exc), **details)
    if record.state not in TERMINAL:
        record.transition(State.FAILED, reason=reason, **state_fields)


def _acceptance_checks(spec: TaskSpec) -> Iterator[str]:
    for item in spec.acceptance:
        if isinstance(item, str) and item.startswith("check: "):
            name = item.removeprefix("check: ")
        elif isinstance(item, dict) and item.keys() == {"check"}:
            name = item["check"]
        else:
            continue
        if isinstance(name, str) and CHECK_NAME.fullmatch(name):
            yield name


def start_task(config: Config, spec_path: Path | TaskSpec, store: TaskStore,
               profile: str | None = None, *, foreground: bool = False,
               base_branch: str | None = None, ignore_deps: bool = False,
               submitted_by: str | None = None) -> TaskRecord:
    """Create and queue a task under the caller's scheduler lock."""
    spec = spec_path if isinstance(spec_path, TaskSpec) else parse_task(spec_path)
    project = config.project(spec.project)
    onboarding.require_approved(config, project)
    configured = [check.name for check in project.check_list()]
    for name in _acceptance_checks(spec):
        if name not in configured:
            raise TaskSpecError(
                f"{spec.source or spec.id}: unknown acceptance check {name!r} for {project.name}; "
                f"configured checks: {', '.join(configured) or '(none)'}"
            )
    selected = resolve_profile(config, spec.tags, profile or spec.profile)
    base = base_branch if base_branch is not None else spec.base_branch or project.base_branch
    branch = project.task_branch(spec.id, base) if project.isolation == "worktree" else base
    # Foreground runs record Git preparation failures in drive_task's task history.
    if not foreground:
        verify_base_branch(project.repo, base)
        verify_branch_name(project.repo, branch, "branch_name")

    def initialize(record: TaskRecord) -> None:
        issues = open_issues.carried(store, spec.project, spec.id, spec.depends_on)
        if issues:
            record.events.append("pack", role="worker", carried=[issue.as_event() for issue in issues])
        record.update(repo=str(project.repo.resolve()), base_branch=base, branch=branch, tokens_billable=0, budget_base=0,
                      driver_recoveries=0, children=[],
                      token_budget_per_task=config.limits.token_budget_per_task, review_rounds=0)
        if ignore_deps:
            record.update(ignore_deps=True)
        if foreground:
            record.update(pid=os.getpid(), pid_created=process_created(os.getpid()),
                          foreground_command=command_digest(psutil.Process().cmdline()))
        record.transition(State.QUEUED)
        if submitted_by is not None:
            record.events.append("human", action="submit", by=submitted_by, base_branch=base)

    return store.publish(spec, selected.name, initialize)


def fail_dependency_change(record: TaskRecord, decision: prepare.Decision, **state_fields: Any) -> None:
    record.events.append(
        "error", round=record.round, reason="dependency_change", digest=decision.digest,
        changed_inputs=decision.changed_inputs,
        message="Dependency inputs changed: " + ", ".join(decision.changed_inputs),
        hint=f"Review the changes and run orch approve {record.id} --dependencies to accept.",
    )
    record.transition(State.FAILED, reason="dependency_change", **state_fields)


def reopen_task(record: TaskRecord, reason: str = "", by: str = "cli", *,
                profile: str | None = None, switch_worker: bool = False) -> TaskRecord:
    """Queue verification, a fresh start or pending rework in the preserved checkout."""
    if record.meta.get("integrating") is not None:
        raise StoreError(f"{record.id}: integration in progress, resume the run first")
    if record.state != State.FAILED:
        raise StoreError(f"{record.id}: cannot reopen state {record.state.value}; expected failed")
    states = record.events.read({"state"})
    failed = states[-1] if states and states[-1].get("to") == State.FAILED.value else {}
    previous_reason = failed.get("reason")
    pending = record.meta.get("review_pending", False)
    worktree = record.meta.get("worktree")
    blocked = previous_reason == "commands_not_approved"
    first_start = (blocked and failed.get("from") == State.QUEUED.value and record.round == 0
                   and not worktree and not record.meta.get("resume_mode") and not pending)
    if not first_start and (not worktree or not Path(worktree).is_dir()):
        raise StoreError(f"{record.id}: cannot reopen: worktree is missing")
    previous_profile = record.meta.get("profile")
    pid = record.meta.get("pid")
    if pid and psutil.pid_exists(pid):
        raise StoreError(f"{record.id}: driver pid {pid} is still finishing")
    auto = by == "auto"
    if auto and previous_reason == "process_left":
        raise StoreError(f"{record.id}: check the remaining installer processes before reopening")
    stop_errors = []
    for child in record.meta.get("children", []):
        if child.get("role") != "prepare" or not child.get("pid"):
            continue
        created = child.get("created")
        if created is None and previous_reason == "process_left":
            # An explicit reopen acknowledges the PID check. Never kill an unidentified process.
            continue
        try:
            proc.stop_tree(child["pid"], created=created)
        except (proc.ProcError, psutil.Error, OSError) as exc:
            stop_errors.append(f"installer PID {child['pid']} ({exc})")
    if stop_errors:
        raise StoreError(f"{record.id}: cannot reopen: " + "; ".join(stop_errors))
    if record.meta.get("prepare_interrupted") and previous_reason != "process_left":
        previous_reason = "prepare_interrupted"
    if worktree and previous_reason == "prepare_interrupted" and not auto:
        try:
            prepare.interruption_path(Path(worktree)).unlink(missing_ok=True)
        except (OSError, WorktreeError) as exc:
            raise StoreError(f"{record.id}: cannot acknowledge interrupted preparation: {exc}") from exc
    fields = {"reason": reason, "previous_reason": previous_reason}
    approval_updates: dict[str, str | None] = {}
    if worktree and (commit := record.meta.get("commit")):
        try:
            wt = open_worktree(Path(record.meta["repo"]), Path(worktree),
                               record.meta["branch"], record.meta["base_commit"])
            parent = undo_approval(wt, commit, record.meta.get("base_branch"))
            if parent is not None:
                (record.dir / "approved.patch").unlink(missing_ok=True)
                approval_updates.update(base_commit=parent, commit=None, patch=None)
                fields["undone_commit"] = commit
        except (WorktreeError, OSError) as exc:
            raise StoreError(f"{record.id}: cannot reopen: {exc}") from exc
    # A refusal happens before the driver consumes its queued mode. Preserve it
    # even if a profile switch cleared the session on the previous reopen.
    mode: str | None
    if first_start:
        mode = None
    elif blocked and record.meta.get("resume_mode"):
        mode = record.meta["resume_mode"]
    elif pending or (blocked and failed.get("from") == State.CHANGES_REQUESTED.value):
        mode = "rework"
    elif record.meta.get("session") or (previous_reason == "dependency_change" and record.meta.get("accepted_prepare")):
        mode = "verify"
    else:
        mode = "restart"
    record.transition(State.QUEUED, reopened=True, reason=reason, meta_updates=dict(
        resume_mode=mode, budget_base=record.meta.get("tokens_billable", 0),
        prepare_interrupted=False, children=[], **approval_updates,
        **({} if auto else {"driver_recoveries": 0}),
        **({"profile": profile} if profile is not None else {}),
        **({"session": None} if switch_worker else {}),
    ), **({"auto": True} if auto else {}), **({"restart": True} if mode == "restart" else {}))
    if auto:
        record.events.append("recovery", round=record.round, action="auto_reopen",
                             attempt=record.meta["driver_recoveries"], **fields)
    else:
        if profile is not None:
            fields.update(profile_from=previous_profile, profile_to=profile)
        record.events.append("human", round=record.round, action="reopen", by=by, **fields)
    return record


def run_task(config: Config, spec_path: Path, store: TaskStore,
             opts: RunOptions | None = None) -> TaskRecord:
    opts = opts or RunOptions()
    with SchedulerLock(config.server.data_dir) as lock:
        if not lock.acquired:
            raise StoreError(f"{lock.path}: queue is busy")
        record = start_task(config, spec_path, store, opts.profile, foreground=True)
    return drive_task(config, record, opts)


def _check_feedback(result: CheckResult) -> str:
    prefix = f"The {result.name} check failed twice. Second attempt:\n" if result.first_failure else ""
    if result.errors:
        return prefix + format_issues(result.errors[:20])
    summary = (f"{result.name}: exit={result.exit_code}, timed_out={result.timed_out}, "
               f"crashed={result.crashed}, forbidden_hits={result.forbidden_hits}")
    stderr = result.log_path.with_name(result.log_path.name + ".stderr")
    parts = [summary, format_issues(result.new_warnings[:20]),
             log_tail(stderr) if stderr.exists() else "", log_tail(result.log_path)]
    return prefix + "\n\n".join(part.rstrip() for part in parts if part.strip())


class _TaskDriver:
    """Per-cycle execution state and stage methods for drive_task."""

    def __init__(self, config: Config, record: TaskRecord, opts: RunOptions) -> None:
        self.config = config
        self.record = record
        self.opts = opts
        self.started = time.monotonic()
        self.quota_waited = 0.0
        self.lock_waited = 0.0
        self.resume_mode = record.meta.get("resume_mode") if record.state == State.QUEUED else None
        self.rework = record.state == State.CHANGES_REQUESTED or self.resume_mode == "rework"
        self.verify_only = self.resume_mode == "verify"
        self.restart = self.resume_mode == "restart"
        self.abort = opts.abort if opts.abort is not None else threading.Event()
        self.stop_polling = threading.Event()
        self.abort_file = record.dir / "ABORT"
        self.wt: Worktree | None = None
        self.validation_outputs: set[str] = set(record.meta.get("validation_outputs", []))
        self.self_validation_runs = 0
        self.validation_executables: set[str] = set()
        self.validation_mode = "orchestrator"
        self.round = record.round
        self.worker_env: dict[str, str] | None = None
        self.first_prompt = ""
        self.watcher = threading.Thread(
            target=self._poll_abort, name=f"orch-abort-{record.id}", daemon=True
        )
        self.spec: TaskSpec
        self.project: Project
        self.checks: list[CheckSpec]
        self.verification: tuple[Path, str, str, list[CheckSpec], str] | None = None
        self.flaky = False
        self.exclusive: bool
        self.profile: Profile
        self.worker: Worker

    @contextmanager
    def _track_child(self, role: str) -> Iterator[Callable[[int], None]]:
        def on_spawn(pid: int) -> None:
            self.record.update(children=[{"pid": pid, "created": process_created(pid), "role": role}])

        try:
            yield on_spawn
        finally:
            self.record.update(children=[])

    def _resume_state_fields(self) -> dict[str, bool]:
        if self.resume_mode == "rework":
            return {"rework": True}
        if self.restart:
            return {"restart": True}
        if self.verify_only:
            return {"verify_only": True}
        return {}

    def _transition(self, state: State, **fields: Any) -> None:
        fields.update(self._resume_state_fields())
        self.record.transition(state, **fields)

    def _fail_sandbox(self, message: str) -> None:
        self.record.events.append(
            "error", round=self.round, reason="sandbox_unavailable", message=message,
            hint=sandbox_repair_hint(self.config.workers.get(self.profile.worker)),
        )
        self._transition(State.FAILED, reason="sandbox_unavailable")

    def _over_budget(self) -> bool:
        limit = self.record.meta["token_budget_per_task"]
        return limit is not None and self.record.meta["tokens_billable"] - self.record.meta["budget_base"] > limit

    def _review_ready(self, **fields: object) -> None:
        if self._over_budget():
            fields["over_budget"] = True
        self._transition(State.AWAITING_REVIEW, **fields)

    def _poll_abort(self) -> None:
        while not self.stop_polling.is_set():
            if self.abort_file.exists():
                self.abort.set()
                return
            self.stop_polling.wait(1)

    def _cancelled(self) -> bool:
        if self.abort_file.exists():
            self.abort.set()
        if not self.abort.is_set():
            return False
        if self.record.state not in TERMINAL:
            self._transition(State.ABANDONED, reason="aborted")
        return True

    def _task_time_remaining(self) -> float:
        limit = self.config.limits.task_timeout_min
        if limit is None:
            return float("inf")
        elapsed = time.monotonic() - self.started - self.quota_waited - self.lock_waited
        return limit * 60 - elapsed

    def _expired(self) -> bool:
        if self._task_time_remaining() > 0:
            return False
        self._transition(State.FAILED, reason="task_timeout")
        return True

    def _wait_for_quota(self, worker_name: str) -> bool:
        wait_started = time.monotonic()
        waiting = False
        try:
            while not self._cancelled():
                block = check_worker_quota(self.config, self.worker, self.record.id, datetime.now, self.abort)
                if self._cancelled():
                    return False
                if block is None:
                    if waiting:
                        self.record.events.append(
                            "quota", round=self.round, phase="resume", worker=worker_name,
                            waited_s=time.monotonic() - wait_started,
                        )
                    return True
                delay = (block.until - datetime.now().astimezone()).total_seconds()
                if delay <= 0:
                    continue
                waited_so_far = time.monotonic() - wait_started if waiting else 0.0
                if self.quota_waited + waited_so_far + delay > self.config.limits.quota_max_wait_h * 3600:
                    self.record.events.append(
                        "error", round=self.round, reason="worker_quota",
                        message=f"Quota wait exceeds the task limit: {block.message}",
                        until=block.until.isoformat(),
                    )
                    self._transition(State.FAILED, reason="worker_quota")
                    return False
                if not waiting:
                    waiting = True
                    wait_started = time.monotonic()
                    self.record.events.append(
                        "quota", round=self.round, phase="wait", worker=worker_name,
                        until=block.until.isoformat(), message=block.message,
                    )
                self.abort.wait(min(60, delay))
            return False
        finally:
            if waiting:
                self.quota_waited += time.monotonic() - wait_started

    def _on_event(self, event: dict) -> None:
        kind = event.get("kind")
        if kind == "session" and (session := event.get("session")):
            if session != self.record.meta.get("session"):
                self.record.update(session=session)
        if kind == "command":
            cmd = event.get("cmd", "")
            if kill_by_name(cmd):
                self.record.events.append("audit", round=self.record.round, warning="kill_by_name", cmd=cmd)
            if self.validation_mode == "agent+verify" and any(
                name in cmd.casefold() for name in self.validation_executables
            ):
                self.self_validation_runs += 1
        if kind in {"command", "file_change", "error"}:
            self.record.events.append("agent_event", round=self.record.round, **event)

    def _run_worker_turn(self, turn_prompt: str, cwd: Path) -> WorkerTurn:
        self.self_validation_runs = 0
        with self._track_child("worker") as on_spawn:
            turn = self.worker.run_turn(
                self.profile, turn_prompt, cwd=cwd, sandbox=self.project.sandbox,
                out_dir=self.record.dir / "rounds", round=self.round,
                resume_session=self.record.meta.get("session") or None,
                timeout_s=self.config.limits.turn_timeout_min * 60, on_event=self._on_event,
                abort=self.abort, env=self.worker_env, on_spawn=on_spawn,
            )
        self.record.update(
            session=turn.session_id or self.record.meta.get("session"),
            tokens_billable=self.record.meta["tokens_billable"] + turn.tokens_in
            - turn.tokens_cached_in + turn.tokens_out,
            **({"review_pending": False} if self.record.meta.get("review_pending") and turn.ok else {}),
        )
        self.record.events.append(
            "agent_turn", round=self.round, session=self.record.meta["session"], usage="turn",
            profile=self.profile.name, model=self.profile.model_label, effort=self.profile.effort_label,
            tokens_in=turn.tokens_in, tokens_cached_in=turn.tokens_cached_in,
            tokens_out=turn.tokens_out, tokens_reasoning_out=turn.tokens_reasoning_out,
            duration_s=turn.duration_s, exit=turn.exit_code, ok=turn.ok,
            timed_out=turn.timed_out, errors=turn.errors, unavailable=turn.unavailable,
            quota=turn.quota, worker=self.worker.name, cost_usd=turn.cost_usd,
            sandbox_broken=getattr(turn, "sandbox_broken", False),
            validation_mode=self.validation_mode, self_validation_runs=self.self_validation_runs,
        )
        if turn.aborted:
            self.abort.set()
        return turn

    def _prepare_worktree(self) -> Worktree | None:
        if self.resume_mode:
            self._transition(State.PREPARING, meta_updates=dict(round=self.record.round + 1, resume_mode=None))
        if self.rework or self.resume_mode:
            self.wt = open_worktree(
                Path(self.record.meta["repo"]), Path(self.record.meta["worktree"]),
                self.record.meta["branch"], self.record.meta["base_commit"],
            )
            return self.wt
        self._transition(State.PREPARING)
        if self._cancelled():
            return None
        base = self.record.meta.get("base_branch", self.project.base_branch)
        if self.project.isolation == "worktree":
            wt = create_worktree(
                self.project.repo, self.project.worktree_root, self.spec.id,
                f"refs/heads/{base}", self.record.meta.get("branch"),
            )
            self.wt = wt
        else:
            wt = in_place(self.project.repo)
            self.wt = wt
            if wt.branch != base:
                raise WorktreeError(f"{wt.repo}: in-place task requires base branch {base!r} checked out")
        self.record.update(worktree=str(wt.path), branch=wt.branch, base_commit=wt.base_commit,
                           repo=str(wt.repo))
        return wt

    def _build_initial_prompts(self, wt: Worktree) -> str:
        if self.project.worker_temp == "worktree":
            temporary = wt.path / ORCH_TMP
            temporary.mkdir(parents=True, exist_ok=True)
            self.worker_env = {"TEMP": str(temporary), "TMP": str(temporary)}
        try:
            standing_rules = (
                self.project.standing_rules.read_text(encoding="utf-8-sig")
                if self.project.standing_rules is not None else None
            )
        except (OSError, UnicodeError) as exc:
            raise ConfigError(
                f"{self.config.path}: projects.{self.project.name}.standing_rules "
                f"({self.project.standing_rules}): {exc}"
            ) from exc
        commands = [(check.name, str(wt.path / check.cwd), expand(check.cmd, wt.path))
                    for check in self.checks]
        if self.validation_mode == "agent+verify":
            self.validation_executables = {
                PureWindowsPath(split_command(cmd, Path(cwd))[0]).name.casefold()
                for _, cwd, cmd in commands
            }
        self.first_prompt = initial_prompt(
            self.spec, self.project, standing_rules, self.validation_mode, commands, self.exclusive,
            restart=self.restart, carried=open_issues.received(TaskStore(self.config.server.data_dir), self.record),
            carried_path=self.record.dir / "carried.md",
        )
        if not self.rework:
            return self.first_prompt
        comments = Path(self.record.meta["review_comments_path"]).read_text(encoding="utf-8-sig")
        prompt = review_prompt(comments, self.validation_mode, commands, self.exclusive,
                               initial=None if self.record.meta.get("session") else self.first_prompt)
        return prompt + dependency_rule(self.project)

    def _run_sandbox_preflight(self, wt: Worktree) -> bool:
        worker_config = self.config.workers.get(self.profile.worker)
        supports_sandbox = getattr(self.worker, "supports_sandbox_exec", None)
        if not (isinstance(worker_config, CodexConfig) and worker_config.sandbox_preflight
                and self.project.sandbox != "danger-full-access"
                and supports_sandbox is not None and supports_sandbox()):
            return True
        with self._track_child("sandbox_preflight") as on_spawn:
            preflight = run_sandbox_preflight(
                self.worker, worker_config, cwd=wt.path, sandbox=self.project.sandbox,
                env=self.worker_env, log_path=self.record.round_path(self.round, "sandbox-preflight.txt"),
                abort=self.abort, on_spawn=on_spawn,
            )
        self.record.events.append("audit", round=self.round, check="sandbox_preflight",
                                  ok=preflight.ok, duration_s=preflight.duration_s)
        if preflight.aborted:
            self.abort.set()
        if self._cancelled():
            return False
        if not preflight.ok:
            self._fail_sandbox(preflight.message)
            return False
        return True

    def _execute_worker_turn_with_retries(self, wt: Worktree, prompt: str) -> bool:
        def retry_prompt(message: str) -> str:
            if not self.record.meta.get("session"):
                return prompt
            if self.record.meta.get("review_pending"):
                return message + "\n\n" + prompt
            return message

        turn_prompt = prompt
        unavailable_attempt = 0
        while True:
            if not self._wait_for_quota(self.worker.name) or self._cancelled() or self._expired():
                return False
            turn = self._run_worker_turn(turn_prompt, wt.path)
            if not turn.quota:
                clear_worker(self.config.server.data_dir, self.worker.name,
                             expired_at=datetime.now().astimezone())
            if self._cancelled():
                return False
            if getattr(turn, "sandbox_broken", False):
                self._fail_sandbox(turn.sandbox_error or (turn.errors[-1] if turn.errors else ""))
                return False
            if turn.quota:
                message = turn.quota_message or (turn.errors[-1] if turn.errors else "Worker quota exhausted")
                until = (
                    turn.quota_reset_at + timedelta(seconds=self.config.limits.quota_margin_s)
                    if turn.quota_reset_at is not None
                    else datetime.now().astimezone() + timedelta(minutes=self.config.limits.quota_default_wait_min)
                )
                until = block_worker(self.config.server.data_dir, self.worker.name, until, message, self.record.id)
                self.record.events.append("error", round=self.round, reason="worker_quota",
                                          message=message, until=until.isoformat())
                turn_prompt = retry_prompt(_RESUME_QUOTA_PROMPT)
                continue
            if not turn.unavailable:
                break
            unavailable_attempt += 1
            message = turn.unavailable_message or (
                turn.errors[-1] if turn.errors else "Model service unavailable"
            )
            self.record.events.append("error", round=self.round, reason="worker_unavailable",
                                      message=message, attempt=unavailable_attempt)
            if self._cancelled():
                return False
            if unavailable_attempt > self.config.limits.unavailable_retries:
                self._transition(State.FAILED, reason="worker_unavailable")
                return False
            backoffs = self.config.limits.unavailable_backoff_s
            delay = backoffs[min(unavailable_attempt - 1, len(backoffs) - 1)]
            self.abort.wait(max(0.0, min(delay, self._task_time_remaining())))
            if self._cancelled() or self._expired():
                return False
            turn_prompt = retry_prompt(_RESUME_UNAVAILABLE_PROMPT)
        if self._cancelled():
            return False
        if not turn.ok:
            reason = "worker_timeout" if turn.timed_out else "worker_failed"
            self.record.events.append("error", round=self.round, reason=reason,
                                      message="; ".join(turn.errors) or f"{self.worker.name} exited {turn.exit_code}")
            self._transition(State.FAILED, reason=reason)
            return False
        return True

    @contextmanager
    def _check_lock(self, exclusive: bool) -> Iterator[bool]:
        if not exclusive:
            yield True
            return
        if self._cancelled() or self._expired():
            yield False
            return
        waiting_since = time.monotonic()
        path = test_lock_path(self.config.server.data_dir, self.project.name)
        while not self._cancelled():
            with FileLock(path, timeout=0.05, abort=self.abort) as lock:
                if not lock.acquired:
                    continue
                waited = time.monotonic() - waiting_since
                self.lock_waited += waited
                if self._cancelled() or self._expired():
                    break
                self.record.events.append(
                    "lock", round=self.round, name=f"{self.project.name}.tests", waited_s=waited,
                )
                yield True
                return
        yield False

    def _run_check(self, check: CheckSpec, index: int, worktree: Path) -> CheckResult:
        suffix = f"check.{index:02d}.{quote(check.name, safe='')}.log"
        log = self.record.round_path(self.round, suffix)

        def attempt(path: Path) -> CheckResult:
            with self._track_child(check.name) as on_spawn:
                return run_check(check, worktree, path, abort=self.abort, on_spawn=on_spawn)

        try:
            result = run_with_retry(check, log, attempt, stopped=lambda: (
                self.abort.is_set() or self.abort_file.exists() or self._task_time_remaining() <= 0
            ))
        except Exception:
            if self.verification:
                verified.invalidate(*self.verification)
            raise
        if (not result.ok or result.flaky) and self.verification:
            verified.invalidate(*self.verification)
        self.record.events.append("check", round=self.round, **result.event_fields())
        if result.aborted:
            self.abort.set()
        return result

    def _prepare_dependencies(self, wt: Worktree) -> bool:
        if not self.project.prepare and not prepare.interruption_path(wt.path).exists():
            return True
        if self._cancelled() or self._expired():
            return False
        with self._track_child("prepare") as on_spawn:
            result = prepare.run(
                self.project.prepare, wt, self.record.round_path(self.round, "prepare.log"),
                task=True, accepted=self.record.meta.get("accepted_prepare"), abort=self.abort,
                on_spawn=on_spawn, stop=lambda: self._cancelled() or self._expired(),
            )
        for step in result.steps:
            self.record.events.append(
                "prepare", round=self.round, ok=step.ok and (step is not result.steps[-1] or result.ok),
                exit=step.exit_code, timed_out=step.timed_out, duration_s=step.duration_s,
                log_path=str(step.log_path), changed_inputs=result.changed_inputs,
            )
        if self.record.state in TERMINAL or self._cancelled() or self._expired():
            return False
        if result.interrupted:
            self.record.events.append("error", round=self.round, reason="prepare_interrupted",
                                      paths=result.interrupted, message=result.error)
            self._transition(State.FAILED, reason="prepare_interrupted", meta_updates={"prepare_interrupted": True})
            return False
        if result.blocked:
            fail_dependency_change(self.record, result.blocked, **self._resume_state_fields())
            return False
        if not result.ok:
            tail = result.tail()
            self.record.events.append("error", round=self.round, reason="prepare_failed",
                                      message=f"{result.error}\n{tail}".rstrip(), log_tail=tail)
            self._transition(State.FAILED, reason="prepare_failed")
            return False
        return True

    def _validate_checks(self, wt: Worktree) -> CheckResult | None:
        self._transition(State.CHECKING)
        tree = commit_tree(wt, exclude=self.validation_outputs, exclude_globs=self.project.artifact_paths)
        self.verification = (self.config.server.data_dir, self.project.name, tree, self.checks,
                             prepare.digest(self.project.prepare, wt.path))
        verified.invalidate(*self.verification)
        self.flaky = False
        index = 0
        for group in check_groups(self.checks):
            with self._check_lock(group[0].exclusive) as ready:
                if not ready:
                    return None
                for check in group:
                    if self._cancelled() or self._expired():
                        return None
                    index += 1
                    result = self._run_check(check, index, wt.path)
                    self.flaky |= result.flaky
                    if self._cancelled() or self._expired():
                        return None
                    if not result.ok:
                        return result
        return None

    def _record_verification(self, checked: Snapshot) -> None:
        # A requested check can change inputs used by a subsequent required check.
        if not self.verification:
            return
        requested = False
        for check in self.checks:
            if check.run == "requested":
                requested = True
            elif requested:
                return
        if self.validation_outputs or any(glob_match(path, pattern) for path in checked.files
                                          for pattern in self.project.artifact_paths):
            return
        try:
            verified.write(*self.verification,
                           task=self.record.id, round=self.round, source="task")
        except Exception as exc:
            logging.warning("Could not record verification for %s: %s", self.record.id, exc)

    def _audit(self, before: Snapshot, after: Snapshot, **fields: object) -> bool:
        result = audit(before, after, self.project.forbidden_paths,
                       self.project.max_changed_files, ignore=self.validation_outputs,
                       artifact_paths=self.project.artifact_paths)
        self.record.events.append("audit", round=self.round, **asdict(result), **fields)
        return bool(result.violations)

    def _validate_and_audit(self, wt: Worktree, before: Snapshot) -> tuple[bool, str, str]:
        violations = self._audit(before, snapshot(wt))
        if self._cancelled():
            return True, "", ""
        if violations:
            self._review_ready(reason="audit_violation")
            return True, "", ""
        if self._expired() or not self._prepare_dependencies(wt):
            return True, "", ""

        if not self.checks:
            self._review_ready()
            return True, "", ""

        validation_before = snapshot(wt)
        try:
            failure = self._validate_checks(wt)
        finally:
            validation_after = snapshot(wt)
            missing = object()
            # M1: once classified, outputs stay ignored even if the worker edits them.
            self.validation_outputs.update(
                path for path in validation_before.files.keys() | validation_after.files.keys()
                if validation_before.files.get(path, missing)
                != validation_after.files.get(path, missing)
            )
            self.record.update(validation_outputs=sorted(self.validation_outputs))
        if self.record.state in TERMINAL or self._cancelled():
            return True, "", ""
        if failure is None:
            if not self.flaky and validation_before == validation_after:
                self._record_verification(validation_after)
            self._review_ready()
            return True, "", ""
        return False, failure.name, _check_feedback(failure)

    def _handle_validation_failure(self, name: str, feedback: str, fix_rounds: int) -> tuple[int, str] | None:
        if self._over_budget():
            self._transition(State.FAILED, reason="token_budget")
            return None
        fix_rounds += 1
        if fix_rounds > self.config.limits.max_fix_rounds:
            self._transition(State.FAILED, reason="max_fix_rounds")
            return None
        switched = False
        if fix_rounds % self.config.routing.escalate_after_fix_rounds == 0:
            next_profile = escalate(self.config, self.profile.name)
            if next_profile is not None:
                old = self.profile.name
                old_worker = self.profile.worker
                self.profile = self.config.profile(next_profile)
                self.worker = get_worker(self.config, self.profile)
                switched = old_worker != self.profile.worker
                if switched:
                    self.record.update(session=None)
                    self.record.events.append("agent_event", round=self.round, kind="worker_switch",
                                              **{"from": old_worker, "to": self.profile.worker})
                self.record.update(profile=self.profile.name)
                self.record.events.append("agent_event", round=self.round, kind="escalate",
                                          **{"from": old, "to": self.profile.name})
        self._transition(State.FIXING)
        prompt = fix_prompt(name, feedback, self.round, self.validation_mode, self.exclusive)
        if switched or not self.record.meta.get("session"):
            prompt = self.first_prompt + "\n\n## Previous attempt\n\n" + prompt
        else:
            prompt += dependency_rule(self.project)
        self.verify_only = False
        self.round += 1
        return fix_rounds, prompt

    def run(self) -> TaskRecord:
        try:
            self.spec = self.record.spec()
            self.project = self.config.project(self.spec.project)
            onboarding.require_approved(self.config, self.project)
            self.checks = self.project.checks_for(_acceptance_checks(self.spec))
            self.exclusive = any(check.exclusive for check in self.checks)
            self.profile = self.config.profile(self.record.meta["profile"])
            saved_mode = self.record.meta.get("validation_mode") if self.rework or self.resume_mode else None
            self.validation_mode = saved_mode or resolve_validation_mode(
                self.config, self.project, self.profile.worker
            )
            self.record.update(validation_mode=self.validation_mode, artifact_paths=list(self.project.artifact_paths))
            # An explicit budget still applies on rework. A new unlimited default must not erase an older limit.
            budget = self.config.limits.token_budget_per_task
            if budget is None:
                budget = self.record.meta.get("token_budget_per_task")
            self.record.update(
                pid=os.getpid(), pid_created=process_created(os.getpid()), children=[],
                **({"review_pending": True} if self.rework and "review_pending" not in self.record.meta else {}),
                tokens_billable=self.record.meta.get("tokens_billable", 0),
                validation_outputs=sorted(self.validation_outputs),
                budget_base=self.record.meta.get("tokens_billable", 0),
                token_budget_per_task=budget,
            )
            self.watcher.start()
            if self._cancelled():
                self.record.update(resume_mode=None)
                return self.record
            wt = self._prepare_worktree()
            if wt is None:
                return self.record
            self.wt = wt
            prompt = self._build_initial_prompts(wt)
            self.worker = get_worker(self.config, self.profile)
            if self._cancelled() or self._expired():
                return self.record
            self.round = self.record.round if self.resume_mode else self.record.round + 1
            self.record.update(round=self.round)
            if not self._prepare_dependencies(wt):
                return self.record
            self._transition(State.CODING, validation_mode=self.validation_mode)
            if not self._run_sandbox_preflight(wt):
                return self.record
            fix_rounds = 0
            while True:
                self.record.update(round=self.round)
                if self._cancelled() or self._expired():
                    return self.record
                before = snapshot(wt)
                if self._cancelled():
                    return self.record
                if self.verify_only or (self.resume_mode == "rework" and fix_rounds == 0):
                    base = Snapshot(wt.base_commit, {})
                    if not self.verify_only:
                        # Record any unaudited failed turn. The revision may fix it.
                        self._audit(base, before, before_rework=True)
                    before = base
                if not self.verify_only and not self._execute_worker_turn_with_retries(wt, prompt):
                    return self.record
                done, name, feedback = self._validate_and_audit(wt, before)
                if done:
                    return self.record
                next_step = self._handle_validation_failure(name, feedback, fix_rounds)
                if next_step is None:
                    return self.record
                fix_rounds, prompt = next_step
        except KeyboardInterrupt:
            self.abort.set()
            self._cancelled()
            return self.record
        except Exception as exc:
            _exception(self.record, exc, **self._resume_state_fields())
            raise
        finally:
            self.stop_polling.set()
            if self.watcher.ident is not None:
                self.watcher.join()
            try:
                try:
                    (self.record.dir / "report.md").write_text(
                        build_report(self.record, self.wt), encoding="utf-8"
                    )
                except OSError as exc:
                    raise StoreError(f"{self.record.dir / 'report.md'}: {exc}") from exc
            except Exception as exc:
                _exception(self.record, exc, **self._resume_state_fields())
                raise
            finally:
                self.record.update(pid=None, pid_created=None, foreground_command=None)


def drive_task(config: Config, record: TaskRecord,
               opts: RunOptions | None = None) -> TaskRecord:
    """Drive one review cycle; fix_rounds restarts at zero for every cycle."""
    opts = opts or RunOptions()
    if record.state not in {State.QUEUED, State.CHANGES_REQUESTED}:
        raise StoreError(f"{record.id}: cannot drive state {record.state.value}")
    pid = record.meta.get("pid")
    if pid and pid != os.getpid() and psutil.pid_exists(pid):
        raise StoreError(f"{record.id}: driver pid {pid} is still alive")
    return _TaskDriver(config, record, opts).run()


def acceptance_statuses(record: TaskRecord, current: list[dict]) -> Iterator[tuple[str, str]]:
    """Match named acceptance checks to their last result in the current round."""
    try:
        spec = record.spec()
    except TaskSpecError:
        # Recovery can still report the event history when task.md is unreadable.
        return
    statuses = {
        event.get("name"): check_status(event)
        for event in current if event["type"] == "check" and event.get("source") != "integration"
        and ("ok" in event or "exit" in event)
    }
    for name in _acceptance_checks(spec):
        yield name, statuses.get(name, "not run")


def build_report(record: TaskRecord, wt: Worktree | None = None) -> str:
    """Render persisted results, including tasks that failed before preparation."""
    meta = record.meta
    lines = [f"# {record.id}: {meta['title']}", ""]
    for key in ("state", "profile", "branch", "worktree"):
        lines.append(f"- {key.capitalize()}: {meta.get(key) or '(none)'}")
    total = meta.get("tokens_billable", 0)
    cycle = total - meta.get("budget_base", 0)
    limit = meta.get("token_budget_per_task", "unknown")
    if limit is None:
        limit = "no limit"
    lines.append(f"- Billable tokens: {total} (this cycle: {cycle} / {limit})")
    lines.append(f"- Review rounds: {meta.get('review_rounds', 0)}")
    base = meta.get("base_branch")
    if meta.get("merged") and meta.get("merge_dir"):
        lines.append(f"- Merged into {base or 'base'} in {meta['merge_dir']}"
                     f" ({meta.get('merged_via') or 'merge-commit'})")
    elif record.state == State.APPROVED:
        lines.append(f"- Approved, awaiting merge into {base or 'base'}")
    elif record.state == State.AWAITING_HUMAN and base and meta.get("repo"):
        # The base may be checked out in another worktree; a merge would run there.
        try:
            lines.append(f"- Merge target: {base} in {merge_dir(Path(meta['repo']), base)}")
        except WorktreeError as exc:
            lines.append(f"- Merge target: {base} ({exc})")
    events = record.events.read()
    recoveries = [event for event in events if event["type"] == "recovery"]
    if recoveries:
        lines.append(f"- Automatic recoveries: {len(recoveries)} (last: {recoveries[-1]['reason']})")
    states = [event for event in events if event["type"] == "state"]
    if states and states[-1].get("reason"):
        lines.append(f"- Reason: {states[-1]['reason']}")
    rounds: dict[int, list[dict]] = {}
    usage = TurnUsage()
    for event in events:
        if event.get("type") == "agent_turn":
            event = usage.normalize(event)
        if event.get("round", 0) > 0:
            rounds.setdefault(event["round"], []).append(event)
        elif event["type"] == "check" and event.get("source") == "integration":
            rounds.setdefault(0, []).append(event)
    for name, status in acceptance_statuses(record, rounds.get(record.round, [])):
        lines.append(f"- Acceptance check {name}: {status}")
    for round, entries in sorted(rounds.items()):
        lines.extend(["", f"## Round {round}" if round else "## Integration", ""])
        warnings = []
        for event in entries:
            if event["type"] == "agent_turn":
                worker = f" ({event['worker']})" if "worker" in event else ""
                lines.append(
                    f"- Worker turn{worker}: {event['model']} / {event['effort']}; ok={event['ok']}; "
                    f"tokens in={event['tokens_in']}, cached={event['tokens_cached_in']}, "
                    f"out={event['tokens_out']}, reasoning={event['tokens_reasoning_out']}; "
                    f"duration={event['duration_s']:.2f}s"
                )
            elif event["type"] == "check":
                label = "Integration check" if event.get("source") == "integration" else "Check"
                status = check_status(event) if event.get("flaky") else f"ok={event.get('ok')}"
                line = (f"- {label} {event.get('name', '?')}: {status}; exit={event.get('exit')}; "
                        f"timed_out={event.get('timed_out')}")
                for key in ("error_count", "crashed", "forbidden_hits"):
                    if key in event:
                        label = "errors" if key == "error_count" else key
                        line += f"; {label}={event.get(key)}"
                lines.append(line)
            elif event["type"] == "audit":
                if event.get("check") == "sandbox_preflight":
                    lines.append(f"- Sandbox preflight: ok={event['ok']}, "
                                 f"duration={event['duration_s']:.2f}s")
                elif warning := event.get("warning"):
                    warnings.append(f"  - {warning}: {event['cmd']}")
                else:
                    summary = "; ".join(event["violations"]) or "no violations"
                    if ignored := event.get("ignored", []):
                        summary += f"; ignored {len(ignored)} validation outputs"
                    label = "Audit before rework" if event.get("before_rework") else "Audit"
                    lines.append(f"- {label}: {summary}")
            elif event["type"] == "review":
                lines.append(f"- Review: {event['verdict']}; by={event['by']}; "
                             f"comments={event.get('comments_path', '(none)')}")
            elif event["type"] == "error":
                lines.append(f"- Error: {event['message']}")
                if hint := event.get("hint"):
                    lines.append(f"- Hint: {hint}")
        if warnings:
            lines.extend(["- Warnings:", *warnings])
    final_path = record.dir / "rounds" / f"r{record.round}.final.md"
    try:
        final = final_path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        final = "(No final message.)"
    lines.extend(["", "## Final worker message", "", final, "", "## Diff --stat", ""])
    try:
        if wt is None and meta.get("worktree") and meta.get("base_commit"):
            path = Path(meta["worktree"])
            wt = open_worktree(Path(meta.get("repo") or path), path,
                               meta["branch"], meta["base_commit"])
        stat = (diff(wt, stat=True, exclude=set(meta.get("validation_outputs", [])),
                     artifact_paths=meta.get("artifact_paths", []))
                if wt is not None else "(No worktree.)")
    except WorktreeError as exc:
        stat = f"Diff unavailable: {exc}"
    lines.extend(["```text", stat.rstrip(), "```", ""])
    return "\n".join(lines)
