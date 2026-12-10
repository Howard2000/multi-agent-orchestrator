"""Foreground execution of one task through coding, validation, and repair."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import os
from pathlib import Path, PureWindowsPath
import threading
import time

import psutil

from orch.audit_rules import kill_by_name
from orch.workers import WorkerTurn, get_worker
from orch.config import CodexConfig, Config, ConfigError, Project, escalate, resolve_profile
from orch.doctor import load_capabilities, run_sandbox_preflight, sandbox_repair_hint
from orch.locks import FileLock, test_lock_path
from orch.proc import command_digest, process_created
from orch.prompts import fix_prompt, initial_prompt, review_prompt
from orch.quota import block_worker, clear_worker, worker_block
from orch.runner import TestResult, expand, format_issues, log_tail, run_build, run_test, split_command
from orch.states import State, TERMINAL
from orch.store import StoreError, TaskRecord, TaskStore
from orch.taskspec import TaskSpec, parse_task
from orch.worktree import (
    ORCH_TMP, Snapshot, Worktree, WorktreeError, audit, create_worktree, diff, in_place, merge_dir,
    open_worktree, snapshot, verify_base_branch, verify_branch_name,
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
        capabilities = report["capabilities"]
        if capabilities.get("sandbox_build") is True and (
            not project.tests or capabilities.get("sandbox_tests") is True
        ):
            return "agent+verify"
    return "orchestrator"


@dataclass
class RunOptions:
    profile: str | None = None
    abort: threading.Event | None = None


def _exception(record: TaskRecord, exc: Exception, **state_fields: object) -> None:
    # "type" is reserved for the event envelope.
    record.events.append("error", round=record.round,
                         error_type=type(exc).__name__, message=str(exc))
    if record.state not in TERMINAL:
        record.transition(State.FAILED, reason=str(exc), **state_fields)


def start_task(config: Config, spec_path: Path | TaskSpec, store: TaskStore,
               profile: str | None = None, *, foreground: bool = False,
               base_branch: str | None = None) -> TaskRecord:
    """Create and queue a task without running a worker."""
    spec = spec_path if isinstance(spec_path, TaskSpec) else parse_task(spec_path)
    project = config.project(spec.project)
    selected = resolve_profile(config, spec.tags, profile or spec.profile)
    base = base_branch if base_branch is not None else spec.base_branch or project.base_branch
    branch = project.task_branch(spec.id, base) if project.isolation == "worktree" else base
    # Foreground runs record Git preparation failures in drive_task's task history.
    if not foreground:
        verify_base_branch(project.repo, base)
        verify_branch_name(project.repo, branch, "branch_name")
    record = store.create(spec, selected.name)
    record.update(base_branch=base, branch=branch, tokens_billable=0, budget_base=0,
                  driver_recoveries=0, children=[],
                  token_budget_per_task=config.limits.token_budget_per_task, review_rounds=0)
    if foreground:
        record.update(pid=os.getpid(), pid_created=process_created(os.getpid()),
                      foreground_command=command_digest(psutil.Process().cmdline()))
    record.transition(State.QUEUED)
    return record


def reopen_task(record: TaskRecord, reason: str = "", by: str = "cli", *,
                profile: str | None = None) -> TaskRecord:
    """Queue a failed task for verification or a fresh session in its preserved checkout."""
    if record.state != State.FAILED:
        raise StoreError(f"{record.id}: cannot reopen state {record.state.value}; expected failed")
    worktree = record.meta.get("worktree")
    if not worktree or not Path(worktree).is_dir():
        raise StoreError(f"{record.id}: cannot reopen: worktree is missing")
    restart = not record.meta.get("session")
    previous_profile = record.meta.get("profile")
    pid = record.meta.get("pid")
    if pid and psutil.pid_exists(pid):
        raise StoreError(f"{record.id}: driver pid {pid} is still finishing")
    previous_reason = next((event.get("reason") for event in reversed(record.events.read({"state"}))
                            if event.get("to") == State.FAILED.value), None)
    auto = by == "auto"
    record.update(resume_mode="restart" if restart else "verify",
                  budget_base=record.meta.get("tokens_billable", 0),
                  **({} if auto else {"driver_recoveries": 0}),
                  **({"profile": profile} if profile is not None else {}))
    record.transition(State.QUEUED, reopened=True, reason=reason,
                      **({"auto": True} if auto else {}), **({"restart": True} if restart else {}))
    if auto:
        record.events.append("recovery", round=record.round, action="auto_reopen", reason=reason,
                             previous_reason=previous_reason, attempt=record.meta["driver_recoveries"])
    else:
        fields = {"reason": reason, "previous_reason": previous_reason}
        if profile is not None:
            fields.update(profile_from=previous_profile, profile_to=profile)
        record.events.append("human", round=record.round, action="reopen", by=by, **fields)
    return record


def run_task(config: Config, spec_path: Path, store: TaskStore,
             opts: RunOptions = RunOptions()) -> TaskRecord:
    return drive_task(config, start_task(config, spec_path, store, opts.profile, foreground=True), opts)


def drive_task(config: Config, record: TaskRecord,
               opts: RunOptions = RunOptions()) -> TaskRecord:
    """Drive one review cycle; fix_rounds restarts at zero for every cycle."""
    if record.state not in {State.QUEUED, State.CHANGES_REQUESTED}:
        raise StoreError(f"{record.id}: cannot drive state {record.state.value}")
    pid = record.meta.get("pid")
    if pid and pid != os.getpid() and psutil.pid_exists(pid):
        raise StoreError(f"{record.id}: driver pid {pid} is still alive")
    started = time.monotonic()
    quota_waited = 0.0
    rework = record.state == State.CHANGES_REQUESTED
    resume_mode = record.meta.get("resume_mode") if record.state == State.QUEUED else None
    verify_only = resume_mode == "verify"
    restart = resume_mode == "restart"
    abort = opts.abort if opts.abort is not None else threading.Event()
    stop_polling = threading.Event()
    abort_file = record.dir / "ABORT"
    wt: Worktree | None = None
    validation_outputs: set[str] = set(record.meta.get("validation_outputs", []))

    @contextmanager
    def track_child(role: str) -> Iterator[Callable[[int], None]]:
        def on_spawn(pid: int) -> None:
            record.update(children=[{"pid": pid, "created": process_created(pid), "role": role}])

        try:
            yield on_spawn
        finally:
            record.update(children=[])

    def validate_tests(worktree: Path) -> list[TestResult]:
        results = []
        for test in project.tests:
            if abort.is_set():
                break
            with track_child(test.name) as on_spawn:
                result = run_test(test, worktree, record.round_path(round, f"test.{test.name}.log"),
                                  abort=abort, on_spawn=on_spawn)
            results.append(result)
            if result.aborted or not result.ok:
                break
        return results

    def resume_state_fields() -> dict[str, bool]:
        if restart:
            return {"restart": True}
        if verify_only:
            return {"verify_only": True}
        return {}

    def transition(state: State, **fields: object) -> None:
        record.transition(state, **fields, **resume_state_fields())

    def fail_sandbox(message: str) -> None:
        record.events.append("error", round=round, reason="sandbox_unavailable", message=message,
                             hint=sandbox_repair_hint(config.workers.get(profile.worker)))
        transition(State.FAILED, reason="sandbox_unavailable")

    def over_budget() -> bool:
        return record.meta["tokens_billable"] - record.meta["budget_base"] > config.limits.token_budget_per_task

    def review_ready(**fields: object) -> None:
        if over_budget():
            fields["over_budget"] = True
        transition(State.AWAITING_REVIEW, **fields)

    def poll_abort() -> None:
        while not stop_polling.is_set():
            if abort_file.exists():
                abort.set()
                return
            stop_polling.wait(1)

    watcher = threading.Thread(target=poll_abort, name=f"orch-abort-{record.id}", daemon=True)

    def cancelled() -> bool:
        if abort_file.exists():
            abort.set()
        if not abort.is_set():
            return False
        if record.state not in TERMINAL:
            transition(State.ABANDONED, reason="aborted")
        return True

    def task_time_remaining() -> float:
        return config.limits.task_timeout_min * 60 - (time.monotonic() - started - quota_waited)

    def expired() -> bool:
        if task_time_remaining() > 0:
            return False
        transition(State.FAILED, reason="task_timeout")
        return True

    def wait_for_quota(worker_name: str) -> bool:
        nonlocal quota_waited
        wait_started = time.monotonic()
        waiting = False
        try:
            while not cancelled():
                now = datetime.now().astimezone()
                block = worker_block(config.server.data_dir, worker_name, now)
                if block is None:
                    if waiting:
                        record.events.append("quota", round=round, phase="resume", worker=worker_name,
                                             waited_s=time.monotonic() - wait_started)
                    return True
                delay = (block.until - now).total_seconds()
                if quota_waited + (time.monotonic() - wait_started if waiting else 0) + delay > (
                    config.limits.quota_max_wait_h * 3600
                ):
                    record.events.append("error", round=round, reason="worker_quota",
                                         message=f"Quota wait exceeds the task limit: {block.message}",
                                         until=block.until.isoformat())
                    transition(State.FAILED, reason="worker_quota")
                    return False
                if not waiting:
                    waiting = True
                    wait_started = time.monotonic()
                    record.events.append("quota", round=round, phase="wait", worker=worker_name,
                                         until=block.until.isoformat(), message=block.message)
                abort.wait(min(60, delay))
            return False
        finally:
            if waiting:
                quota_waited += time.monotonic() - wait_started

    self_validation_runs = 0
    validation_executables: set[str] = set()
    validation_mode = "orchestrator"

    def on_event(event: dict) -> None:
        nonlocal self_validation_runs
        kind = event.get("kind")
        if kind == "session" and (session := event.get("session")):
            if session != record.meta.get("session"):
                record.update(session=session)
        if kind == "command":
            cmd = event.get("cmd", "")
            if kill_by_name(cmd):
                record.events.append("audit", round=record.round, warning="kill_by_name", cmd=cmd)
            if validation_mode == "agent+verify" and any(
                name in cmd.casefold() for name in validation_executables
            ):
                self_validation_runs += 1
        if kind in {"command", "file_change", "error"}:
            record.events.append("codex_event", round=record.round, **event)

    def run_worker_turn(turn_prompt: str, cwd: Path) -> WorkerTurn:
        nonlocal self_validation_runs
        self_validation_runs = 0
        with track_child("worker") as on_spawn:
            turn = worker.run_turn(
                profile, turn_prompt, cwd=cwd, sandbox=project.sandbox,
                out_dir=record.dir / "rounds", round=round,
                resume_session=record.meta.get("session") or None,
                timeout_s=config.limits.turn_timeout_min * 60, on_event=on_event, abort=abort,
                env=worker_env, on_spawn=on_spawn,
            )
        record.update(session=turn.session_id or record.meta.get("session"),
                      tokens_billable=record.meta["tokens_billable"] + turn.tokens_in
                      - turn.tokens_cached_in + turn.tokens_out)
        record.events.append(
            "codex", round=round, session=record.meta["session"], profile=profile.name,
            model=profile.model, effort=profile.effort, tokens_in=turn.tokens_in,
            tokens_cached_in=turn.tokens_cached_in, tokens_out=turn.tokens_out,
            tokens_reasoning_out=turn.tokens_reasoning_out, duration_s=turn.duration_s,
            exit=turn.exit_code, ok=turn.ok, timed_out=turn.timed_out, errors=turn.errors,
            unavailable=turn.unavailable, quota=turn.quota, worker=worker.name, cost_usd=turn.cost_usd,
            sandbox_broken=getattr(turn, "sandbox_broken", False),
            validation_mode=validation_mode, self_validation_runs=self_validation_runs,
        )
        if turn.aborted:
            abort.set()
        return turn

    try:
        spec = record.spec()
        project = config.project(spec.project)
        profile = config.profile(record.meta["profile"])
        saved_mode = record.meta.get("validation_mode") if rework or resume_mode else None
        validation_mode = saved_mode or resolve_validation_mode(config, project, profile.worker)
        record.update(validation_mode=validation_mode, artifact_paths=list(project.artifact_paths))
        record.update(pid=os.getpid(), pid_created=process_created(os.getpid()), children=[],
                      driver_recoveries=0 if rework else record.meta.get("driver_recoveries", 0),
                      tokens_billable=record.meta.get("tokens_billable", 0),
                      validation_outputs=sorted(validation_outputs),
                      budget_base=record.meta.get("tokens_billable", 0),
                      token_budget_per_task=config.limits.token_budget_per_task)
        watcher.start()
        if cancelled():
            record.update(resume_mode=None)
            return record
        if verify_only or restart:
            record.update(round=record.round + 1)
            transition(State.PREPARING)
        record.update(resume_mode=None)
        if rework or verify_only or restart:
            wt = open_worktree(Path(record.meta["repo"]), Path(record.meta["worktree"]),
                               record.meta["branch"], record.meta["base_commit"])
        else:
            transition(State.PREPARING)
            if cancelled():
                return record
            base = record.meta.get("base_branch", project.base_branch)
            if project.isolation == "worktree":
                wt = create_worktree(project.repo, project.worktree_root, spec.id,
                                     f"refs/heads/{base}", record.meta.get("branch"))
            else:
                wt = in_place(project.repo)
                if wt.branch != base:
                    raise WorktreeError(f"{wt.repo}: in-place task requires base branch {base!r} checked out")
            record.update(worktree=str(wt.path), branch=wt.branch, base_commit=wt.base_commit,
                          repo=str(wt.repo))
        worker_env = None
        if project.worker_temp == "worktree":
            temporary = wt.path / ORCH_TMP
            temporary.mkdir(parents=True, exist_ok=True)
            worker_env = {"TEMP": str(temporary), "TMP": str(temporary)}
        try:
            standing_rules = (project.standing_rules.read_text(encoding="utf-8-sig")
                              if project.standing_rules is not None else None)
        except (OSError, UnicodeError) as exc:
            raise ConfigError(f"{config.path}: projects.{project.name}.standing_rules "
                              f"({project.standing_rules}): {exc}") from exc
        commands: list[tuple[str, str, str]] = []
        if project.build is not None:
            commands.append(("build", str(wt.path / project.build.cwd), expand(project.build.cmd, wt.path)))
        commands.extend((test.name, str(wt.path / test.cwd), expand(test.cmd, wt.path))
                        for test in project.tests)
        if validation_mode == "agent+verify":
            validation_executables = {
                PureWindowsPath(split_command(cmd, Path(cwd))[0]).name.casefold()
                for _, cwd, cmd in commands
            }
        first_prompt = initial_prompt(spec, project, standing_rules, validation_mode, commands,
                                      restart=restart)
        prompt = first_prompt
        if rework:
            comments = Path(record.meta["review_comments_path"]).read_text(encoding="utf-8-sig")
            prompt = review_prompt(comments, validation_mode, commands, project.exclusive_tests)
        worker = get_worker(config, profile)
        if cancelled() or expired():
            return record
        round = record.round if verify_only or restart else record.round + 1
        record.update(round=round)
        transition(State.CODING, validation_mode=validation_mode)
        worker_config = config.workers.get(profile.worker)
        supports_sandbox = getattr(worker, "supports_sandbox_exec", None)
        if (isinstance(worker_config, CodexConfig) and worker_config.sandbox_preflight
                and project.sandbox != "danger-full-access"
                and supports_sandbox is not None and supports_sandbox()):
            with track_child("sandbox_preflight") as on_spawn:
                preflight = run_sandbox_preflight(
                    worker, worker_config, cwd=wt.path, sandbox=project.sandbox, env=worker_env,
                    log_path=record.round_path(round, "sandbox-preflight.txt"),
                    abort=abort, on_spawn=on_spawn,
                )
            record.events.append("audit", round=round, check="sandbox_preflight",
                                 ok=preflight.ok, duration_s=preflight.duration_s)
            if preflight.aborted:
                abort.set()
            if cancelled():
                return record
            if not preflight.ok:
                fail_sandbox(preflight.message)
                return record
        fix_rounds = 0
        while True:
            record.update(round=round)
            if cancelled() or expired():
                return record
            before = snapshot(wt)
            if cancelled():
                return record
            if verify_only:
                # Audit the entire preserved checkout against its original base.
                before = Snapshot(wt.base_commit, {})
            else:
                turn_prompt = prompt
                unavailable_attempt = 0
                while True:
                    if not wait_for_quota(worker.name) or cancelled() or expired():
                        return record
                    turn = run_worker_turn(turn_prompt, wt.path)
                    if not turn.quota:
                        clear_worker(config.server.data_dir, worker.name, expired_at=datetime.now().astimezone())
                    if cancelled():
                        return record
                    if getattr(turn, "sandbox_broken", False):
                        fail_sandbox(turn.sandbox_error or (turn.errors[-1] if turn.errors else ""))
                        return record
                    if turn.quota:
                        message = turn.quota_message or (turn.errors[-1] if turn.errors else "Worker quota exhausted")
                        until = (
                            turn.quota_reset_at + timedelta(seconds=config.limits.quota_margin_s)
                            if turn.quota_reset_at is not None
                            else datetime.now().astimezone() + timedelta(minutes=config.limits.quota_default_wait_min)
                        )
                        until = block_worker(config.server.data_dir, worker.name, until, message, record.id)
                        record.events.append("error", round=round, reason="worker_quota",
                                             message=message, until=until.isoformat())
                        turn_prompt = _RESUME_QUOTA_PROMPT if record.meta.get("session") else prompt
                        continue
                    if not turn.unavailable:
                        break
                    unavailable_attempt += 1
                    message = turn.unavailable_message or (
                        turn.errors[-1] if turn.errors else "Model service unavailable"
                    )
                    record.events.append("error", round=round, reason="worker_unavailable",
                                         message=message, attempt=unavailable_attempt)
                    if cancelled():
                        return record
                    if unavailable_attempt > config.limits.unavailable_retries:
                        transition(State.FAILED, reason="worker_unavailable")
                        return record
                    backoffs = config.limits.unavailable_backoff_s
                    delay = backoffs[min(unavailable_attempt - 1, len(backoffs) - 1)]
                    abort.wait(max(0, min(delay, task_time_remaining())))
                    if cancelled() or expired():
                        return record
                    turn_prompt = _RESUME_UNAVAILABLE_PROMPT if record.meta.get("session") else prompt
                if cancelled():
                    return record
                if not turn.ok:
                    reason = "codex_timeout" if turn.timed_out else "codex_failed"
                    record.events.append("error", round=round, reason=reason,
                                         message="; ".join(turn.errors) or f"Codex exited {turn.exit_code}")
                    transition(State.FAILED, reason=reason)
                    return record
            result = audit(before, snapshot(wt), project.forbidden_paths,
                           project.max_changed_files, ignore=validation_outputs,
                           artifact_paths=project.artifact_paths)
            record.events.append("audit", round=round, **asdict(result))
            if cancelled():
                return record
            if result.violations:
                review_ready(reason="audit_violation")
                return record
            if expired():
                return record

            kind = ""
            feedback = ""
            validation_before = snapshot(wt) if project.build is not None or project.tests else None
            try:
                if project.build is not None:
                    transition(State.BUILDING)
                    if cancelled():
                        return record
                    with track_child("build") as on_spawn:
                        build = run_build(project.build, wt.path, record.round_path(round, "build.log"),
                                          abort=abort, on_spawn=on_spawn)
                    record.events.append(
                        "build", round=round, exit=build.exit_code, ok=build.ok,
                        timed_out=build.timed_out, duration_s=build.duration_s,
                        errors=[asdict(issue) for issue in build.errors[:20]],
                        error_count=len(build.errors), warning_count=len(build.warnings),
                        new_warnings=[asdict(issue) for issue in build.new_warnings[:20]],
                    )
                    if build.aborted:
                        abort.set()
                    if cancelled() or expired():
                        return record
                    if not build.ok:
                        kind = "build"
                        feedback = format_issues(build.errors[:20]) or log_tail(build.log_path)
                if not kind and project.tests:
                    transition(State.TESTING)
                    if cancelled():
                        return record
                    if project.exclusive_tests:
                        waiting_since = time.monotonic()
                        while True:
                            if cancelled() or expired():
                                return record
                            with FileLock(test_lock_path(config.server.data_dir, project.name),
                                          timeout=0.05, abort=abort) as lock:
                                if not lock.acquired:
                                    continue
                                if cancelled() or expired():
                                    return record
                                record.events.append("lock", round=round, name=f"{project.name}.tests",
                                                     waited_s=time.monotonic() - waiting_since)
                                tests = validate_tests(wt.path)
                                break
                    else:
                        tests = validate_tests(wt.path)
                    for test in tests:
                        fields = asdict(test)
                        fields["exit"] = fields.pop("exit_code")
                        fields["log_path"] = str(test.log_path)
                        record.events.append("test", round=round, **fields)
                        if test.aborted:
                            abort.set()
                    if cancelled() or expired():
                        return record
                    failed = [test for test in tests if not test.ok]
                    if failed:
                        kind = "test"
                        feedback = "\n".join(
                            f"{test.name}: exit={test.exit_code}, timed_out={test.timed_out}, "
                            f"crashed={test.crashed}, forbidden_hits={test.forbidden_hits}"
                            for test in failed
                        ) + "\n\n" + log_tail(failed[0].log_path)
            finally:
                if validation_before is not None:
                    validation_after = snapshot(wt)
                    missing = object()
                    # M1: once classified, outputs stay ignored even if the worker edits them.
                    validation_outputs.update(
                        path for path in validation_before.files.keys() | validation_after.files.keys()
                        if validation_before.files.get(path, missing)
                        != validation_after.files.get(path, missing)
                    )
                    record.update(validation_outputs=sorted(validation_outputs))
            if cancelled():
                return record
            if not kind:
                review_ready()
                return record
            if over_budget():
                transition(State.FAILED, reason="token_budget")
                return record
            fix_rounds += 1
            if fix_rounds > config.limits.max_fix_rounds:
                transition(State.FAILED, reason="max_fix_rounds")
                return record
            switched = False
            if fix_rounds % config.routing.escalate_after_fix_rounds == 0:
                next_profile = escalate(config, profile.name)
                if next_profile is not None:
                    old = profile.name
                    old_worker = profile.worker
                    profile = config.profile(next_profile)
                    worker = get_worker(config, profile)
                    switched = old_worker != profile.worker
                    if switched:
                        record.update(session=None)
                        record.events.append("codex_event", round=round, kind="worker_switch",
                                             **{"from": old_worker, "to": profile.worker})
                    record.update(profile=profile.name)
                    record.events.append("codex_event", round=round, kind="escalate",
                                         **{"from": old, "to": profile.name})
            transition(State.FIXING)
            prompt = fix_prompt(kind, feedback, round, validation_mode, project.exclusive_tests)
            if switched:
                prompt = first_prompt + "\n\n## Previous attempt\n\n" + prompt
            verify_only = False
            round += 1
    except KeyboardInterrupt:
        abort.set()
        cancelled()
        return record
    except Exception as exc:
        _exception(record, exc, **resume_state_fields())
        raise
    finally:
        stop_polling.set()
        if watcher.ident is not None:
            watcher.join()
        try:
            try:
                (record.dir / "report.md").write_text(build_report(record, wt), encoding="utf-8")
            except OSError as exc:
                raise StoreError(f"{record.dir / 'report.md'}: {exc}") from exc
        except Exception as exc:
            _exception(record, exc, **resume_state_fields())
            raise
        finally:
            record.update(pid=None, pid_created=None, foreground_command=None)


def build_report(record: TaskRecord, wt: Worktree | None = None) -> str:
    """Render persisted results, including tasks that failed before preparation."""
    meta = record.meta
    lines = [f"# {record.id}: {meta['title']}", ""]
    for key in ("state", "profile", "branch", "worktree"):
        lines.append(f"- {key.capitalize()}: {meta.get(key) or '(none)'}")
    total = meta.get("tokens_billable", 0)
    cycle = total - meta.get("budget_base", 0)
    limit = meta.get("token_budget_per_task", "unknown")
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
    for event in events:
        if event.get("round", 0) > 0:
            rounds.setdefault(event["round"], []).append(event)
    for round, entries in sorted(rounds.items()):
        lines.extend(["", f"## Round {round}", ""])
        warnings = []
        for event in entries:
            if event["type"] == "codex":
                lines.append(
                    f"- Codex: {event['model']} / {event['effort']}; ok={event['ok']}; "
                    f"tokens in={event['tokens_in']}, cached={event['tokens_cached_in']}, "
                    f"out={event['tokens_out']}, reasoning={event['tokens_reasoning_out']}; "
                    f"duration={event['duration_s']:.2f}s"
                )
            elif event["type"] == "build":
                lines.append(f"- Build: ok={event['ok']}; errors={event['error_count']}")
            elif event["type"] == "test":
                lines.append(f"- Test {event['name']}: ok={event['ok']}; exit={event['exit']}; "
                             f"timed_out={event['timed_out']}; crashed={event['crashed']}; "
                             f"forbidden_hits={event['forbidden_hits']}")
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
                    lines.append("- Audit: " + summary)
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
    lines.extend(["", "## Final Codex message", "", final, "", "## Diff --stat", ""])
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
