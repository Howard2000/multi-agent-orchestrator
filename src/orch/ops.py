"""Task operations shared by interactive clients and the HTTP API."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import hashlib
from pathlib import Path
import re
import sys
import time

import psutil

from orch import home, onboarding, open_issues as issues_log, prepare, programs, rejections, scheduler
from orch.config import MERGE_METHODS, Config, Project, resolve_profile
from orch.pipeline import build_report, fail_dependency_change, reopen_task, start_task
from orch.plan.handoff import write_task_note
from orch.states import State, TERMINAL
from orch.store import StoreError, TaskRecord, TaskStore
from orch.taskspec import TaskSpecError, parse_task
from orch.worktree import (
    ORCH_TMP, SandboxDelete, Worktree, WorktreeError, changed_files, commit_all, commit_tree, diff,
    check_merge_target, export_commit_patch, git, glob_match, merge_dir, merge_into_base, open_worktree,
    rebase_task, remove_worktree,
)
from orch.workers import get_worker, merge_env


Launch = Callable[[TaskRecord], int]
Schedule = Callable[[Config, TaskStore, Launch], list[str]]


class OpsError(Exception):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Submitted:
    id: str
    state: str
    pid: int | None
    waiting: bool
    busy: int
    limit: int
    log: str


@dataclass(frozen=True)
class Scheduled:
    launched: list[str]
    busy: int
    limit: int


@dataclass(frozen=True)
class Aborted:
    id: str
    state: str
    requested: bool


@dataclass(frozen=True)
class Finding:
    key: str
    text: str


@dataclass(frozen=True)
class ApprovalPreview:
    id: str
    title: str
    project: str
    branch: str
    base_branch: str
    diffstat: str
    rounds: int
    review_rounds: int
    last_review_verdict: str | None
    tokens_billable: int
    merge_method: str = "merge-commit"
    current_branch: str | None = None   # branch checked out in merge_dir
    project_default: bool = False
    merge_dir: str | None = None        # where --merge would run (the base's checkout, else the repo)
    merge_ready: bool = False
    not_ready_reason: str | None = None
    findings: list[Finding] = field(default_factory=list)

    @property
    def permits(self) -> list[str]:
        return [finding.key for finding in self.findings]


@dataclass(frozen=True)
class MergePreview:
    id: str
    branch: str
    base_branch: str
    merge_method: str
    merge_dir: str
    current_branch: str | None
    merge_ready: bool
    not_ready_reason: str | None
    diffstat: str


@dataclass(frozen=True)
class Merged:
    id: str
    merge_method: str
    merge_commit: str
    merge_dir: str


@dataclass(frozen=True)
class Approved:
    id: str
    commit: str | None
    patch: str | None
    merged: bool
    merge_commit: str | None
    marked_merged: bool
    skipped: list[str]
    merge_method: str = "merge-commit"
    branch_deleted: bool = False
    merge_dir: str | None = None


@contextmanager
def _changing_queue(config: Config, *, timeout: float | None = 5.0) -> Iterator[None]:
    # Publish the complete task change before a scheduler can start its driver.
    with scheduler.SchedulerLock(config.server.data_dir, timeout=timeout) as lock:
        if not lock.acquired:
            raise OpsError(f"{lock.path}: queue is busy", 409)
        yield


def _load(store: TaskStore, task_id: str) -> TaskRecord:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", task_id):
        raise OpsError(f"Invalid task id: {task_id!r}", 400)
    try:
        record = store.load(task_id)
        if record.meta.get("integrating") is not None:
            raise OpsError(f"{task_id}: integration in progress, resume the run first", 409)
        return record
    except StoreError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            raise OpsError(str(exc), 404) from exc
        raise


def schedule_now(config: Config, store: TaskStore, *, launch: Launch,
                 run_schedule: Schedule = scheduler.schedule) -> Scheduled:
    launched = run_schedule(config, store, launch)
    return Scheduled(launched, len(scheduler.active_drivers(store)), config.limits.max_parallel_workers)


def schedule_submission(config: Config, store: TaskStore, record: TaskRecord, *, launch: Launch,
                        run_schedule: Schedule = scheduler.schedule) -> Submitted:
    pid = None

    def capture_driver(candidate: TaskRecord) -> int:
        nonlocal pid
        launched_pid = launch(candidate)
        if candidate.id == record.id:
            pid = launched_pid
        return launched_pid

    scheduled = schedule_now(config, store, launch=capture_driver, run_schedule=run_schedule)
    record = store.load(record.id)
    if pid is None and scheduler.driver_alive(record):
        pid = record.meta["pid"]  # A concurrent scheduling pass launched the driver.
    return Submitted(record.id, record.state.value, pid, pid is None, scheduled.busy,
                     scheduled.limit, str(record.dir / "driver.log"))


def submit(config: Config, store: TaskStore, spec_path: Path, *, profile: str | None = None,
           base_branch: str | None = None, ignore_deps: bool = False, launch: Launch, by: str) -> Submitted:
    with _changing_queue(config):
        spec = parse_task(spec_path)
        if not ignore_deps:
            unmet = [dep for dep in spec.depends_on
                     if not store.exists(dep) or store.load(dep).state != State.MERGED]
            if unmet:
                raise TaskSpecError(f"{spec_path}: unmet dependencies: {', '.join(unmet)}")
        try:
            record = start_task(config, spec, store, profile, base_branch=base_branch,
                                ignore_deps=ignore_deps, submitted_by=by)
        except WorktreeError as exc:
            raise OpsError(str(exc), 400) from exc
    return schedule_submission(config, store, record, launch=launch)


def reopen(config: Config, store: TaskStore, task_id: str, *, reason: str = "",
           profile: str | None = None, launch: Launch, by: str,
           run_schedule: Schedule = scheduler.schedule) -> Submitted:
    with _changing_queue(config):
        record = _load(store, task_id)
        if profile is not None and profile not in config.profiles:
            raise OpsError(f"{config.path}: unknown profile {profile!r}", 400)
        previous = config.profiles.get(record.meta["profile"])
        switch_worker = profile is not None and (previous is None or previous.worker != config.profile(profile).worker)
        reopen_task(record, reason, by, profile=profile, switch_worker=switch_worker)
    return schedule_submission(config, store, record, launch=launch, run_schedule=run_schedule)


def _dependency_change(config: Config, record: TaskRecord) -> tuple[Worktree, prepare.Decision]:
    states = record.events.read({"state"})
    errors = record.events.read({"error"})
    if (record.state != State.FAILED or not states or states[-1].get("to") != "failed"
            or states[-1].get("reason") != "dependency_change" or not errors
            or errors[-1].get("reason") != "dependency_change" or errors[-1].get("round") != record.round):
        raise OpsError(f"{record.id}: --dependencies requires a failed task with reason dependency_change", 409)
    project = config.project(record.meta["project"])
    wt = open_worktree(project.repo, Path(record.meta["worktree"]), record.meta["branch"], record.meta["base_commit"])
    try:
        decision = prepare.inspect_task(project.prepare, wt)
    except OSError as exc:
        raise OpsError(f"{record.id}: cannot read prepare inputs: {exc}", 409) from exc
    if decision.digest != errors[-1].get("digest") or not decision.changed_inputs:
        raise OpsError(f"{record.id}: prepare inputs or commands changed after the task stopped", 409)
    return wt, decision


def dependency_preview(config: Config, store: TaskStore, task_id: str) -> tuple[prepare.Decision, str]:
    wt, decision = _dependency_change(config, _load(store, task_id))
    stats = []
    for name in decision.changed_inputs:
        options = ["--stat", "--no-ext-diff", "--no-textconv", "--no-color"]
        stat = git(["--literal-pathspecs", "diff", *options, wt.base_commit, "--", name], wt.path)
        if not stat and (wt.path / name).is_file():
            stat = git(["diff", "--no-index", *options, "--", "NUL", name], wt.path, check=False)
        stats.append(stat.rstrip())
    return decision, "\n".join(stats)


def check_dependency_driver(record: TaskRecord) -> None:
    if (pid := record.meta.get("pid")) and psutil.pid_exists(pid):
        raise OpsError(f"{record.id}: driver pid {pid} is still finishing", 409)


def accept_dependencies(config: Config, store: TaskStore, task_id: str, *, digest: str,
                        launch: Launch, by: str, run_schedule: Schedule = scheduler.schedule,
                        requested: bool = False) -> Submitted:
    with _changing_queue(config):
        record = _load(store, task_id)
        wt, decision = _dependency_change(config, record)
        if digest != decision.digest:
            raise OpsError(f"{task_id}: dependency change differs from the preview", 409)
        check_dependency_driver(record)
        project = config.project(record.meta["project"])
        blobs = prepare.normalized_inputs(project.prepare, wt, digest)
        record.update(accepted_prepare=digest, accepted_prepare_blobs=blobs)
        record.events.append("human", round=record.round, action="accept_dependencies", by=by,
                             inputs=decision.changed_inputs, digest=digest, **({"requested": True} if requested else {}))
        reopen_task(record, "dependencies accepted", by)
    return schedule_submission(config, store, record, launch=launch, run_schedule=run_schedule)


def abort(config: Config, store: TaskStore, task_id: str, *, by: str) -> Aborted:
    with _changing_queue(config):
        record = _load(store, task_id)
        pid = record.meta.get("pid")
        requested = bool(pid and psutil.pid_exists(pid))
        try:
            if requested:
                (record.dir / "ABORT").touch()
            elif record.state in TERMINAL:
                return Aborted(record.id, record.state.value, False)
            else:
                record.transition(State.ABANDONED, reason="aborted")
                record.update(pid=None, pid_created=None)
                (record.dir / "report.md").write_text(build_report(record), encoding="utf-8")
            record.events.append("human", round=record.round, action="abort", by=by)
        except OSError as exc:
            raise StoreError(f"{record.id}: {exc}") from exc
        return Aborted(record.id, record.state.value, requested)


def fail_review(config: Config, store: TaskStore, task_id: str, paths: list[str]) -> None:
    """Invalidate the checks if a read-only reviewer changed the checkout."""
    # Another project's merge may hold this lock throughout verification. Even
    # after an abort we must invalidate the stale checks before returning.
    with _changing_queue(config, timeout=None):
        record = _load(store, task_id)
        if record.state != State.AWAITING_REVIEW:
            raise StoreError(f"{record.id}: cannot fail review in state {record.state.value}")
        reason = "reviewer_changed_worktree"
        record.transition(State.FAILED, reason=reason)
        record.events.append("error", round=record.round, reason=reason, paths=paths,
                             message=f"Reviewer changed the worktree: {', '.join(paths)}")
        try:
            (record.dir / "report.md").write_text(task_report(record), encoding="utf-8")
        except OSError as exc:
            raise StoreError(f"{record.dir / 'report.md'}: {exc}") from exc


def close_issue(config: Config, store: TaskStore, identity: str, *, reason: str, by: str,
                warnings: list[str]) -> str:
    if not reason.strip() or not by.strip():
        raise StoreError("Issue reason and by must be nonempty")
    with _changing_queue(config):
        source = identity.partition("#")[0]
        if not issues_log.ISSUE_ID.fullmatch(identity) or not store.exists(source):
            raise StoreError(f"Unknown issue {identity!r}")
        origin = store.load(source)
        project = origin.meta.get("project")
        if not isinstance(project, str):
            raise StoreError(f"{origin.dir / 'meta.json'}: missing or invalid project")
        records = issues_log.scan(store, project, warnings)
        for issue in issues_log.collect(records, warnings=warnings):
            if issue.note.id != identity:
                continue
            if issue.closure:
                return f"{identity} already closed by {issue.closure.closed_by}"
            try:
                origin.events.append("issue", action="close", id=identity, hash=issue.note.hash,
                                     by=by.strip(), reason=reason.strip())
            except OSError as exc:
                raise StoreError(f"{origin.events.path}: {exc}") from exc
            return f"{identity} closed by {by.strip()}"
        details = "".join(f"\nWarning: {warning}" for warning in warnings)
        raise StoreError(f"Unknown issue {identity!r}{details}")


def review(config: Config, store: TaskStore, task_id: str, *, verdict: str,
           comments: str | None = None, notes: str | None = None, by: str,
           launch: Launch | None = None, categories: list[str] | None = None,
           lesson: str | None = None, open_issues: list[dict[str, str | None]] | None = None,
           carried: list[dict[str, str]] | None = None, carried_warnings: list[str] | None = None,
           max_review_rounds: int | None = None) -> TaskRecord | Submitted:
    """Record a review and optionally schedule a requested revision immediately."""
    if verdict != "changes_requested" and (categories is not None or lesson is not None):
        raise StoreError(f"{task_id}: categories and lesson require changes_requested")
    try:
        normalized_categories = rejections.normalize_categories(categories or [])
        normalized_lesson = rejections.normalize_lesson(lesson) if lesson is not None else None
        issues = issues_log.normalize(open_issues) if open_issues is not None else []
    except ValueError as exc:
        raise StoreError(f"{task_id}: {exc}") from exc
    if issues and verdict != "pass":
        raise StoreError(f"{task_id}: open_issues require a pass verdict")
    rejection_fields: dict[str, list[str] | str] = {}
    if normalized_categories:
        rejection_fields["categories"] = normalized_categories
    if normalized_lesson is not None:
        rejection_fields["lesson"] = normalized_lesson
    record = _load(store, task_id)
    if record.state != State.AWAITING_REVIEW:
        raise StoreError(f"{record.id}: cannot review state {record.state.value}")
    # The driver publishes awaiting_review before writing the report and releasing ownership.
    deadline = time.monotonic() + 10
    while record.meta.get("pid") and psutil.pid_exists(record.meta["pid"]):
        if time.monotonic() >= deadline:
            raise StoreError(f"{record.id}: driver pid {record.meta['pid']} is still finishing")
        time.sleep(0.05)
        record = store.load(task_id)

    with _changing_queue(config):
        record = store.load(task_id)
        if record.state != State.AWAITING_REVIEW:
            raise StoreError(f"{record.id}: cannot review state {record.state.value}")
        if verdict not in {"pass", "changes_requested"}:
            raise StoreError(f"{record.id}: invalid review verdict {verdict!r}")
        review_fields: dict[str, object] = {}
        if carried is not None:
            snapshot = issues_log.received(store, record)
            try:
                answers = issues_log.answers(carried, verdict, received_issues=snapshot, warnings=carried_warnings)
            except ValueError as exc:
                raise StoreError(f"{record.id}: {exc}") from exc
            # A saved headless decision can outlive a legacy snapshot's unique match.
            if carried_warnings:
                review_fields["warnings"] = carried_warnings
            hashes = {i.id: i.hash for i in snapshot}
            if answers:
                review_fields["carried"] = [dict(item, hash=hashes[item["id"]]) for item in answers]
        if notes is not None:
            if not notes.strip():
                raise StoreError(f"{record.id}: planner notes must be non-empty")
            review_fields["notes_chars"] = len(notes)

        def save_text(destination: Path, text: str) -> None:
            try:
                destination.parent.mkdir(exist_ok=True)
                destination.write_text(text, encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise StoreError(f"{destination}: {exc}") from exc

        if verdict == "pass":
            if issues:
                review_fields["open_issues"] = issues
            if notes is not None:
                save_text(record.dir / "planner_notes.md", notes)
            record.events.append("review", round=record.round, by=by, verdict=verdict, **review_fields)
            record.transition(State.REVIEW_PASSED)
            record.transition(State.AWAITING_HUMAN)
            save_text(record.dir / "report.md", task_report(record))
            return record

        cycle = record.meta.get("review_rounds", 0) + 1
        if max_review_rounds is not None and cycle > max_review_rounds:
            raise StoreError(f"{record.id}: max_review_rounds ({max_review_rounds}) would be exceeded")
        if comments is None or not comments.strip():
            raise StoreError(f"{record.id}: review comments must be non-empty")
        destination = record.dir / "reviews" / f"r{cycle}.md"
        save_text(destination, comments)
        if notes is not None:
            save_text(record.dir / "planner_notes.md", notes)
        # A saved planner decision can be replayed after the event but before
        # publication. The destination identifies the review cycle.
        decision = dict(by=by, verdict=verdict,
                        comments_path=str(destination), comments_chars=len(comments),
                        comments_sha256=hashlib.sha256(comments.encode("utf-8")).hexdigest(),
                        **review_fields, **rejection_fields)
        reviews = record.events.read({"review"})
        if (not reviews or reviews[-1].get("round") != record.round
                or any(reviews[-1].get(key) != value for key, value in decision.items())):
            record.events.append("review", round=record.round, **decision)
        record.transition(State.CHANGES_REQUESTED, comments_path=str(destination), meta_updates=dict(
            review_rounds=cycle, review_comments_path=str(destination), review_pending=True,
            driver_recoveries=0, pid=None, pid_created=None, foreground_command=None, children=[],
        ))

    if launch is not None:
        return schedule_submission(config, store, record, launch=launch)
    return record


def task_report(record: TaskRecord) -> str:
    report = build_report(record)
    for event in reversed(record.events.read({"planner"})):
        if (event.get("job") == "review" and event.get("ok")
                and {"worker", "profile", "model", "same_model"} <= event.keys()):
            suffix = ", same model as the worker" if event["same_model"] else ""
            report += f"\nReviewer: {event['profile']} ({event['model']}){suffix}\n"
            break
    if record.state in {State.APPROVED, State.MERGED} and record.meta.get("cleanup_pending"):
        report += "\nWorktree: cleanup pending\n"
    return report


def sandbox_delete(config: Config, project: Project, *, worker_factory: Callable = get_worker) -> SandboxDelete | None:
    try:
        profile = resolve_profile(config, [])
        worker = worker_factory(config, profile)
        if not worker.supports_sandbox_exec():
            return None
    except Exception:
        return None

    def delete(target: Path, cwd: Path) -> bool:
        try:
            log = config.server.data_dir / "logs" / f"sandbox-delete-{time.time_ns()}.log"
            cmd = programs.require("cmd", merge_env(config.workers[profile.worker].env))
            result = worker.sandbox_exec(
                [cmd, "/c", "rd", "/s", "/q", str(target)], cwd=cwd,
                sandbox=project.sandbox, env=None, timeout_s=120, log_path=log,
            )
            return result.exit_code == 0
        except Exception:
            return False

    return delete


def _ancestor(repo: Path, commit: str, branch: str) -> bool:
    try:
        git(["merge-base", "--is-ancestor", commit, branch], repo)
        return True
    except WorktreeError:
        return False


def check_branch_deletion(project: Project, record: TaskRecord) -> bool:
    """Return whether the branch exists, raising if its current tip cannot be deleted."""
    if record.meta.get("integrating") is not None:
        raise WorktreeError(f"{record.id}: integration in progress, resume the run first")
    branch = record.meta["branch"]
    if record.state == State.APPROVED:
        raise WorktreeError(f"{branch}: approved task still needs its branch for merging")
    base = record.meta.get("base_branch", project.base_branch)
    if branch == base:
        raise WorktreeError(f"refusing to delete base branch {base!r}")
    tip = git(["branch", "--list", "--format=%(objectname)", "--", branch], project.repo).strip()
    if tip and record.state == State.MERGED:
        from orch.integration import contained

        ref = f"refs/heads/{base}"
        rewritten = record.meta.get("merged_via") in {"squash", "rebase"}
        safe_tip = (record.meta.get("commit") == tip if rewritten else _ancestor(project.repo, tip, ref))
        if not safe_tip or not contained(project, record, ref):
            raise WorktreeError(f"{branch}: not merged into {base}; refusing deletion")
    return bool(tip)


def delete_task_branch(project: Project, record: TaskRecord) -> None:
    branch = record.meta["branch"]
    if check_branch_deletion(project, record):
        git(["branch", "-D", "--", branch], project.repo)
    record.update(branch_deleted=True, branch_delete_pending=False)


def _delete_after_merge(config: Config, project: Project, wt: Worktree, base: str) -> bool:
    from orch import integration
    from orch.locks import LockError

    if (not project.delete_branch_after_merge or wt.branch == base or wt.path.resolve() == wt.repo.resolve()
            or integration.is_protected(config, project, wt.branch)):
        return False
    try:
        return integration.get(config, project, base) is None
    except (integration.IntegrationError, LockError, OSError) as exc:
        print(f"Warning: keeping {wt.branch} because registration of {base} could not be checked: {exc}",
              file=sys.stderr)
        return False


def _finish_branch_cleanup(project: Project, record: TaskRecord) -> None:
    if record.meta.get("branch_delete_pending") and record.meta.get("worktree_removed"):
        try:
            delete_task_branch(project, record)
        except WorktreeError as exc:
            record.events.append("error", reason="branch_delete_failed", message=str(exc))
            print(f"Warning: {exc}", file=sys.stderr)


def _approval_cleanup(config: Config, project: Project, record: TaskRecord,
                      wt: Worktree, skipped: list[str], remove: Callable, sandbox: Callable) -> None:
    try:
        if wt.path.exists():
            remove(wt, sandbox_delete=sandbox(config, project))
        else:
            git(["worktree", "prune"], wt.repo)
            skipped.append("remove_worktree")
    except Exception as exc:
        message = f"{wt.path}: {exc}"
        print(f"Warning: worktree cleanup failed: {message}", file=sys.stderr)
        record.update(worktree_removed=False, cleanup_pending=True)
        record.events.append("error", reason="worktree_cleanup_failed", message=message)
    else:
        record.update(worktree_removed=True, cleanup_pending=False)


def _merge_cleanup(config: Config, project: Project, record: TaskRecord, wt: Worktree, *,
                   human_approved: bool = True) -> None:
    if record.meta.get("worktree_removed") or (human_approved and not record.meta.get("kept_for_integration")):
        return
    try:
        exclude = set(record.meta.get("validation_outputs", []))
        artifacts = record.meta.get("artifact_paths", project.artifact_paths)
        if wt.path.exists() and _has_extra_changes(wt, record.meta["commit"], exclude, artifacts):
            raise WorktreeError(f"changes beyond recorded commit {record.meta['commit']}")
    except Exception as exc:
        message = f"Keeping worktree {wt.path}: {exc}"
        print(f"Warning: {message}", file=sys.stderr)
        record.update(worktree_removed=False)
        record.events.append("error", reason="worktree_kept", path=str(wt.path), message=message)
        return
    _approval_cleanup(config, project, record, wt, [], remove_worktree, sandbox_delete)


def _approval_record(store: TaskStore, task_id: str, *, mark_merged: bool) -> TaskRecord:
    record = _load(store, task_id)
    if record.state != State.AWAITING_HUMAN and not (mark_merged and record.state == State.APPROVED):
        raise OpsError(f"{task_id}: cannot approve state {record.state.value}", 409)
    return record


def _approval_worktree(project: Project, record: TaskRecord) -> Worktree:
    return Worktree(project.repo, Path(record.meta["worktree"]),
                    record.meta["branch"], record.meta["base_commit"], True)


def _diffstat(record: TaskRecord, project: Project, wt: Worktree, ref: str) -> str:
    if (wt.path / ".git").exists():
        return diff(wt, stat=True, exclude=set(record.meta.get("validation_outputs", [])),
                    artifact_paths=record.meta.get("artifact_paths", project.artifact_paths))
    return git(["diff", "--stat", wt.base_commit, ref], wt.repo)


def _merge_readiness(repo: Path, base: str) -> tuple[str, str | None, str | None]:
    target = repo
    current = None
    try:
        target = merge_dir(repo, base)
        current = git(["branch", "--show-current"], target).strip()
        if current != base:
            return str(target), current, f"{target} is on branch {current or 'detached HEAD'}"
        if git(["status", "--porcelain=v1", "--untracked-files=no"], target):
            return str(target), current, f"{target} has uncommitted tracked changes"
    except WorktreeError as exc:
        return str(target), current, str(exc)
    return str(target), current, None


def audit_findings(record: TaskRecord, *, required: bool = True) -> list[Finding]:
    for event in reversed(record.events.read({"audit"})):
        if event.get("round") == record.round and "violations" in event:
            return [Finding(f"audit:{record.round}:{text}", text) for text in event["violations"]]
    if required:
        return [Finding(f"missing_audit:{record.round}", f"Missing worktree audit for round {record.round}")]
    return []


def _active_integration(config: Config, project: Project, base: str) -> bool:
    from orch import integration

    entry = integration.get(config, project, base)
    return entry is not None and entry.state == "active"


def _approval_findings(project: Project, record: TaskRecord, wt: Worktree, *, active: bool) -> list[Finding]:
    from orch import integration

    # A completed candidate includes integration-side renames and mixtures.
    # Before that point we can still show the exact changes on the task side.
    findings = audit_findings(record, required=active)
    for event in reversed(record.events.read({"audit", "error"})):
        if event.get("round") != record.round:
            continue
        if event["type"] == "audit" and "violations" in event:
            break
        if event.get("reason") in {"audit_violation", "dependency_merge"} and "findings" in event:
            findings = [Finding(**item) for item in event["findings"]]
            if event.get("candidate"):
                return findings
            break
    if not active:
        return findings
    tree = record.meta.get("commit")
    if not tree:
        exclude = set(record.meta.get("validation_outputs", []))
        artifacts = record.meta.get("artifact_paths", project.artifact_paths)
        tree = _worker_tip(wt, exclude, artifacts, record.meta.get("committing"))
        if not tree:
            tree = commit_tree(wt, exclude=exclude, exclude_globs=artifacts)
    findings.extend(integration._prior_commits(record, wt))
    findings.extend(integration._path_findings(project, wt.base_commit, tree))
    return list(dict.fromkeys(findings))


def approval_preview(config: Config, store: TaskStore, task_id: str, *,
                     mark_merged: bool = False, commit: str | None = None) -> ApprovalPreview:
    record = _approval_record(store, task_id, mark_merged=mark_merged)
    project = config.project(record.meta["project"])
    wt = _approval_worktree(project, record)
    ref = (commit or record.meta.get("commit") or wt.branch) if mark_merged else wt.branch
    reviews = record.events.read({"review"})
    base = record.meta.get("base_branch", project.base_branch)
    target, current, reason = _merge_readiness(wt.repo, base)
    active = not mark_merged and _active_integration(config, project, base)
    return ApprovalPreview(task_id, record.meta["title"], project.name, wt.branch, base,
                           _diffstat(record, project, wt, ref), record.round,
                           record.meta.get("review_rounds", 0), reviews[-1].get("verdict") if reviews else None,
                           record.meta.get("tokens_billable", 0), project.merge_method,
                           current, "base_branch" not in record.meta, target, reason is None, reason,
                           _approval_findings(project, record, wt, active=active))


def _merge_record(store: TaskStore, task_id: str) -> TaskRecord:
    record = _load(store, task_id)
    if record.state != State.APPROVED:
        raise OpsError(f"{task_id}: cannot merge state {record.state.value}", 409)
    return record


def merge_preview(config: Config, store: TaskStore, task_id: str) -> MergePreview:
    record = _merge_record(store, task_id)
    project = config.project(record.meta["project"])
    base = record.meta.get("base_branch", project.base_branch)
    branch = record.meta["branch"]
    ref = record.meta.get("commit") or f"refs/heads/{branch}"
    target, current, reason = _merge_readiness(project.repo, base)
    stat = git(["diff", "--stat", f"refs/heads/{base}", ref, "--"], project.repo)
    return MergePreview(task_id, branch, base, project.merge_method, target, current, reason is None, reason, stat)


@dataclass(frozen=True)
class ApprovalServices:
    export_patch: Callable = export_commit_patch
    remove: Callable = remove_worktree
    note: Callable = write_task_note
    sandbox: Callable = sandbox_delete


def _rebase_approval(record: TaskRecord, wt: Worktree, base: str, sha: str, patch: Path,
                     export_patch: Callable, root: Path | None = None) -> str:
    with _rebase_checkout(wt, record.id, root) as checkout:
        rebased = rebase_task(checkout, base)
        if rebased != sha:
            sha = rebased
            record.update(commit=sha)
            patch.unlink(missing_ok=True)
        if not patch.exists():
            export_patch(checkout, sha, patch)
    return sha


def _merge_approval(record: TaskRecord, wt: Worktree, base: str, method: str, message: str,
                   sha: str, patch: Path, export_patch: Callable, skipped: list[str],
                   *, rebase_root: Path | None = None) -> str:
    base_ref = f"refs/heads/{base}"
    squashed = (record.meta.get("merged_via") == "squash" and record.meta.get("merged")
                and _ancestor(wt.repo, record.meta["merge_commit"], base_ref))
    if squashed or _ancestor(wt.repo, f"refs/heads/{wt.branch}", base_ref):
        target = check_merge_target(wt.repo, base)
        result = record.meta["merge_commit"] if squashed else git(["rev-parse", base_ref], wt.repo).strip()
        record.update(merge_commit=result, merged_via=record.meta.get("merged_via") or method,
                      merge_skipped="already merged", merge_dir=str(target))
        skipped.append("merge")
        return sha

    # The base may be checked out in another worktree; checks and the merge run there.
    target = check_merge_target(wt.repo, base)
    record.update(merge_dir=str(target))
    if method == "rebase":
        sha = _rebase_approval(record, wt, base, sha, patch, export_patch, rebase_root)
    result = merge_into_base(wt.repo, wt.branch, base, message=message,
                             method="ff-only" if method == "rebase" else method)
    record.update(merge_commit=result, merged=True, merged_via=method)
    return sha


@contextmanager
def _rebase_checkout(wt: Worktree, task_id: str, root: Path | None) -> Iterator[Worktree]:
    if root is None or (wt.path / ".git").exists():
        yield open_worktree(wt.repo, wt.path, wt.branch, wt.base_commit)
        return
    path = root / f"{task_id}.rebase"
    if path.exists() or path.is_symlink():
        raise WorktreeError(f"Temporary rebase worktree already exists: {path}")
    # A manually removed directory can leave the task branch registered as checked out.
    git(["worktree", "prune"], wt.repo)
    git(["worktree", "add", str(path), wt.branch], wt.repo)
    temporary = replace(wt, path=path)
    try:
        yield temporary
    finally:
        remove_worktree(temporary)


def merge(config: Config, store: TaskStore, task_id: str, *, method: str | None = None, by: str) -> Merged:
    with _changing_queue(config):
        record = _merge_record(store, task_id)
        project = config.project(record.meta["project"])
        base = record.meta.get("base_branch", project.base_branch)
        if home.is_home_config(config.path) and _active_integration(config, project, base):
            onboarding.require_approved(config, project)
        method = project.merge_method if method is None else method
        wt = _approval_worktree(project, record)
        try:
            if method not in MERGE_METHODS:
                raise WorktreeError(f"Unknown merge method {method!r}")
            tip = git(["rev-parse", "--verify", f"refs/heads/{wt.branch}"], wt.repo).strip()
            if tip != record.meta.get("commit"):
                raise WorktreeError(f"{wt.branch}: tip differs from the approved commit")
            _merge_approval(record, wt, base, method, f"{task_id}: {record.meta['title']}",
                            tip, record.dir / "approved.patch", export_commit_patch, [],
                            rebase_root=project.worktree_root)
        except (WorktreeError, StoreError, OSError) as exc:
            record.events.append("error", reason="merge_failed", by=by, message=str(exc))
            raise StoreError(f"{task_id}: merge failed: {exc}") from exc
        commit = record.meta["merge_commit"]
        target = record.meta["merge_dir"]
        method = record.meta["merged_via"]
        record.update(merged=True, branch_delete_pending=_delete_after_merge(config, project, wt, base))
        record.transition(State.MERGED, commit=record.meta["commit"], merged=True)
        record.events.append("merge", by=by, method=method, merge_dir=target,
                             commit=commit, base=base, source="merge")
        record.events.append("human", by=by, action="merge", merge_method=method, merge_dir=target)
        _merge_cleanup(config, project, record, wt)
        _finish_branch_cleanup(project, record)
        try:
            (record.dir / "report.md").write_text(task_report(record), encoding="utf-8")
        except OSError as exc:
            raise StoreError(f"{record.dir / 'report.md'}: {exc}") from exc
        return Merged(task_id, method, commit, target)


def approve(config: Config, store: TaskStore, task_id: str, *, merge: bool = False,
            mark_merged: bool = False, commit: str | None = None, keep_worktree: bool = False,
            message: str | None = None, by: str, permits: list[str] | None = None,
            services: ApprovalServices = ApprovalServices(), requested: bool = False) -> Approved:
    with _changing_queue(config):
        record = _approval_record(store, task_id, mark_merged=mark_merged)
        return _approve_locked(config, record, merge=merge, mark_merged=mark_merged, commit=commit,
                               keep_worktree=keep_worktree, message=message, by=by, permits=permits, services=services,
                               requested=requested)


def _approval_note(config: Config, record: TaskRecord, diffstat: str, note: Callable = write_task_note) -> None:
    try:
        note(config, record, diffstat=diffstat)
    except Exception as exc:
        message = f"{record.id}: handoff note failed: {exc}"
        print(f"Warning: {message}", file=sys.stderr)
        try:
            record.events.append("error", message=message)
        except Exception as event_exc:
            print(f"Warning: could not record handoff error: {event_exc}", file=sys.stderr)


def _has_extra_changes(wt: Worktree, tip: str, exclude: set[str], artifacts: list[str]) -> bool:
    paths = set(changed_files(replace(wt, base_commit=tip)))
    paths.update(git(["diff", "--cached", "--no-renames", "--name-only", "-z", tip, "--"], wt.path).split("\0"))
    return any(path and path not in exclude and not path.casefold().startswith(ORCH_TMP + "/")
               and not any(glob_match(path, pattern) for pattern in artifacts) for path in paths)


def _worker_tip(wt: Worktree, exclude: set[str], artifacts: list[str], pending: dict | None) -> str | None:
    """Reuse a worker's commit only when nothing reviewable remains to commit."""
    tip = git(["rev-parse", "--verify", f"refs/heads/{wt.branch}"], wt.repo).strip()
    if tip == wt.base_commit:
        return None
    # An older attempt may have saved an empty commit intent for ignored
    # leftovers. Never discard an intent for a different parent or tree.
    if pending and (pending["parent"] != tip or pending["tree"] != git(
            ["rev-parse", f"{tip}^{{tree}}"], wt.repo).strip()):
        return None
    return None if _has_extra_changes(wt, tip, exclude, artifacts) else tip


def _commit_reviewed(project: Project, record: TaskRecord, wt: Worktree, commit_message: str,
                     patch: Path, export_patch: Callable, skipped: list[str], *,
                     rebase: bool = False, integrating: bool = False) -> str:
    """Commit and validate the reviewed files without changing the approval state."""
    has_checkout = (wt.path / ".git").exists()
    sha = record.meta.get("commit")
    exclude = set(record.meta.get("validation_outputs", []))
    artifacts = record.meta.get("artifact_paths", project.artifact_paths)
    # A checkout can reach review on an audit violation before validation,
    # or change after review. Never publish an unaccepted dependency change.
    accepted = record.meta.get("accepted_prepare")
    accepted_blobs = record.meta.get("accepted_prepare_blobs") if accepted else None
    if project.prepare and has_checkout:
        decision = prepare.inspect_task(project.prepare, wt)
        if decision.blocked(accepted):
            fail_dependency_change(record, decision)
            (record.dir / "report.md").write_text(task_report(record), encoding="utf-8")
            raise OpsError(f"{record.id}: dependency_change, review with orch approve {record.id} --dependencies", 409)
        if decision.digest != accepted:
            accepted_blobs = None
        elif accepted_blobs is None:
            # Older acceptances recorded only the raw working-file digest.
            accepted_blobs = prepare.normalized_inputs(project.prepare, wt, decision.digest)
    if rebase and not has_checkout:
        raise WorktreeError(f"{wt.path}: task worktree is missing; cannot rebase {wt.branch}")
    branch_ref = f"refs/heads/{wt.branch}"
    if has_checkout and git(["branch", "--show-current"], wt.path).strip() != wt.branch:
        raise WorktreeError(f"{wt.path}: expected task branch {wt.branch!r} checked out")
    pending = record.meta.get("committing")
    if pending or (integrating and sha):
        tip = git(["rev-parse", "--verify", branch_ref], wt.repo).strip()
        if pending and tip != pending["parent"]:
            if git(["show", "-s", "--format=%P %T", tip], wt.repo).strip() != (
                    f"{pending['parent']} {pending['tree']}"):
                raise WorktreeError(f"{wt.branch}: unexpected task tip {tip} after interrupted commit")
            sha = tip
            record.update(commit=sha, committing=None)
        elif sha and tip != sha:
            raise WorktreeError(f"{wt.branch}: tip differs from recorded commit {sha}")
    if sha and _ancestor(wt.repo, sha, branch_ref):
        tip = git(["rev-parse", branch_ref], wt.repo).strip()
        if tip != sha or (has_checkout and _has_extra_changes(wt, sha, exclude, artifacts)):
            raise WorktreeError(f"worktree/branch mismatch: changes beyond recorded commit {sha}")
        skipped.append("commit")
    elif not sha and has_checkout and (worker := _worker_tip(wt, exclude, artifacts, pending)):
        wt = open_worktree(wt.repo, wt.path, wt.branch, wt.base_commit)
        sha = worker
        record.update(commit=sha, worker_commit=sha, committing=None)
        skipped.append("commit")
    else:
        wt = open_worktree(wt.repo, wt.path, wt.branch, wt.base_commit)
        if integrating or pending:
            parent = git(["rev-parse", "HEAD"], wt.path).strip()
            if pending and parent != pending["parent"]:
                raise WorktreeError(f"{wt.branch}: unexpected task tip {parent} after interrupted commit")
            # A failed hook can edit the worktree without creating a commit.
            tree = commit_tree(wt, exclude=exclude, exclude_globs=artifacts)
            record.update(committing=dict(parent=parent, tree=tree))
        sha = commit_all(wt, commit_message, exclude=exclude, exclude_globs=artifacts)
        record.update(commit=sha, **({"committing": None} if integrating or pending else {}))
    if project.prepare:
        # The published tree can differ from the working files, e.g. a
        # worker commit masked by an unstaged restore or an excluded path.
        prepare.verify_commit(project.prepare, wt, sha, accepted_blobs, accepted)
    if patch.exists():
        skipped.append("patch")
    else:
        export_patch(wt, sha, patch)
    record.update(patch=str(patch))
    return sha


def _approve_locked(config: Config, record: TaskRecord, *, merge: bool = False,
                    mark_merged: bool = False, commit: str | None = None, keep_worktree: bool = False,
                    message: str | None = None, by: str, permits: list[str] | None = None,
                    services: ApprovalServices = ApprovalServices(), requested: bool = False) -> Approved:
    """Apply approval while the caller holds the queue lock."""
    project = config.project(record.meta["project"])
    base = record.meta.get("base_branch", project.base_branch)
    active = not mark_merged and _active_integration(config, project, base)
    if merge and active:
        onboarding.require_approved(config, project)
    wt = _approval_worktree(project, record)
    keys = [finding.key for finding in _approval_findings(project, record, wt, active=active)]
    if keys != (permits or []):
        raise OpsError(f"{record.id}: findings changed since the preview. Review them again before approving.", 409)
    retain = active and not (merge or keep_worktree)
    base_ref = f"refs/heads/{base}"
    method = project.merge_method
    commit_message = message or f"{record.id}: {record.meta['title']}"
    ref = (commit or record.meta.get("commit") or wt.branch) if mark_merged else wt.branch
    diffstat = _diffstat(record, project, wt, ref)
    sha = record.meta.get("commit")
    skipped: list[str] = []
    patch = record.dir / "approved.patch"
    try:
        if mark_merged:
            sha = git(["rev-parse", "--verify", "--end-of-options",
                       f"{commit or sha or wt.branch}^{{commit}}"], wt.repo).strip()
            result = git(["rev-parse", base_ref], wt.repo).strip()
            if not _ancestor(wt.repo, sha, result):
                raise WorktreeError(f"{sha}: not an ancestor of {base}")
            try:
                target = str(merge_dir(wt.repo, base))
            except WorktreeError:
                target = None
            record.update(commit=sha, merged=True, manual=True, merged_via="manual",
                          merge_commit=result, merge_dir=target, base_branch=base)
            record.transition(State.MERGED, commit=sha, merged=True, manual=True)
        else:
            sha = _commit_reviewed(project, record, wt, commit_message, patch, services.export_patch,
                                   skipped, rebase=merge and method == "rebase")
            if merge:
                sha = _merge_approval(record, wt, base, method, commit_message, sha, patch,
                                      services.export_patch, skipped)
    except (WorktreeError, StoreError, OSError) as exc:
        record.events.append("error", reason="approval_failed", message=str(exc))
        retained = record.meta.get("commit")
        detail = f"; commit {retained} retained" if retained else ""
        raise StoreError(f"{record.id}: approval failed{detail}; state unchanged: {exc}") from exc
    delete_branch = (merge or mark_merged) and _delete_after_merge(config, project, wt, base)
    record.update(branch_deleted=False, branch_delete_pending=delete_branch, kept_for_integration=retain)
    if not retain and not keep_worktree:
        _approval_cleanup(config, project, record, wt, skipped, services.remove, services.sandbox)
    if not mark_merged:
        record.update(merged=merge, base_branch=base)
        record.transition(State.MERGED if merge else State.APPROVED, commit=sha, merged=merge)
    if merge or mark_merged:
        record.events.append("merge", by=by, method=record.meta["merged_via"],
                             merge_dir=record.meta["merge_dir"], commit=record.meta["merge_commit"],
                             base=base, source="manual" if mark_merged else "approve")
    _finish_branch_cleanup(project, record)
    deleted = record.meta["branch_deleted"]
    if mark_merged:
        record.events.append("human", action="mark_merged", by=by, commit=sha,
                             merge_method=method, branch_deleted=deleted)
    else:
        record.events.append("human", action="approve", by=by, commit=sha, merged=merge, permits=keys,
                             merge_method=method, branch_deleted=deleted,
                             merge_dir=record.meta.get("merge_dir") if merge else None,
                             patch=str(patch), skipped=skipped,
                             cleanup_pending=record.meta.get("cleanup_pending", False),
                             **({"requested": True} if requested else {}))
    _approval_note(config, record, diffstat, services.note)
    try:
        (record.dir / "report.md").write_text(task_report(record), encoding="utf-8")
    except OSError as exc:
        raise StoreError(f"{record.dir / 'report.md'}: {exc}") from exc
    return Approved(record.id, sha, None if mark_merged else str(patch), merge or mark_merged,
                    record.meta.get("merge_commit"), mark_merged, skipped, method, deleted,
                    record.meta.get("merge_dir") if merge else None)
