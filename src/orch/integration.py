"""Milestone integration branches and verified automatic merges."""

from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime
from fnmatch import fnmatchcase
import json
import logging
from pathlib import Path
import re
import threading
from typing import Any, Iterator, Literal
from urllib.parse import quote

from orch import ops, prepare, runner, verified
from orch.config import CheckSpec, Config, Project
from orch.events import EventLog, now_iso
from orch.locks import FileLock, LockError, read_text_with_retry, test_lock_path
from orch.plan.model import Plan, load_plan
from orch.states import State
from orch.store import TaskRecord, TaskStore, _replace_with_retry
from orch.worktree import (
    WorktreeError, branch_checkout, check_merge_target, create_worktree, export_commit_patch, git,
    in_place, merge_into_base, open_worktree, remove_worktree, verify_branch_name,
)


class IntegrationError(Exception):
    """Integration policy, registration or checkout validation failed."""


class UnknownIntegration(IntegrationError):
    """The requested milestone or its registered branch does not exist."""


@dataclass
class IntegrationBranch:
    project: str
    milestone: str
    branch: str
    base_branch: str
    base_commit: str
    worktree: str
    created: str
    created_by: str
    state: Literal["active", "closed"] = "active"
    merges: list[dict] = field(default_factory=list)
    accepted: dict[str, Any] | None = None


@dataclass
class IntegrationResult:
    task: str
    branch: str
    commit: str
    merge_commit: str | None
    verified: bool
    ok: bool
    failure: str | None
    logs: list[str]
    reused_from: dict[str, Any] | None = None


def _project(config: Config, project: str | Project) -> Project:
    return config.project(project if isinstance(project, str) else project.name)


def milestone_slug(milestone: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", milestone.lower()).strip("-")


def branch_for(project: Project, milestone: str) -> str:
    branch = project.integration_prefix + milestone_slug(milestone)
    try:
        verify_branch_name(project.repo, branch, "integration branch")
    except WorktreeError as exc:
        raise IntegrationError(f"{project.name}/{branch}: {exc}") from exc
    return branch


def is_protected(config: Config, project: str | Project, branch: str) -> bool:
    project = _project(config, project)
    return (any(fnmatchcase(branch, pattern) for pattern in project.protected_branches)
            or any(p.base_branch == branch and p.repo.resolve() == project.repo.resolve()
                   for p in config.projects.values()))


def _registry_path(config: Config, project: Project) -> Path:
    return config.server.data_dir / "integration" / f"{quote(project.name, safe='')}.json"


def _branch_lock(config: Config, project: Project, branch: str, *,
                 abort: threading.Event | None = None) -> FileLock:
    registry = _registry_path(config, project)
    safe = quote(branch.replace("/", "-"), safe="")
    return FileLock(registry.with_name(f"{registry.stem}.{safe}.lock"), timeout=None, abort=abort)


def _decode(project: Project, key: str, value: dict) -> IntegrationBranch:
    entry = IntegrationBranch(**value)
    strings = ("project", "milestone", "branch", "base_branch", "base_commit", "worktree",
               "created", "created_by")
    if (not all(isinstance(value[k], str) for k in strings)
            or entry.project != project.name or entry.branch != key
            or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", entry.base_commit)
            or not entry.base_branch or not Path(entry.worktree).is_absolute()
            or value["state"] not in ("active", "closed") or not isinstance(value["merges"], list)):
        raise ValueError(f"invalid registration for {key!r}")
    if entry.accepted is not None:
        info = entry.accepted
        if (entry.state != "closed" or not isinstance(info, dict)
                or type(info.get("partial")) is not bool or not isinstance(info.get("by"), str)
                or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", info["merge_commit"])):
            raise ValueError(f"invalid acceptance record for {key!r}")
        datetime.fromisoformat(info["ts"])
    datetime.fromisoformat(entry.created)
    for merge in entry.merges:
        if (not isinstance(merge, dict) or type(merge["verified"]) is not bool
                or not all(isinstance(merge[k], str) for k in ("task", "commit", "merge_commit", "ts"))):
            raise ValueError(f"invalid merge record for {key!r}")
        datetime.fromisoformat(merge["ts"])
        origin = merge.setdefault("reused_from", None)
        if origin is not None:
            if (not isinstance(origin, dict) or not merge["verified"]
                    or not isinstance(origin["task"], str) or type(origin["round"]) is not int):
                raise ValueError(f"invalid verification source for {key!r}")
            datetime.fromisoformat(origin["ts"])
    return entry


@contextmanager
def _registry(config: Config, project: Project, branch: str = "*", *,
              abort: threading.Event | None = None) -> Iterator[tuple[Path, dict[str, IntegrationBranch]]]:
    path = _registry_path(config, project)
    with FileLock(path.with_suffix(".lock"), timeout=None, abort=abort) as lock:
        if not lock.acquired:
            raise IntegrationError(f"{project.name}/{branch}: registry lookup aborted")
        try:
            try:
                contents = read_text_with_retry(path)
            except FileNotFoundError:
                branches = {}
            else:
                raw = json.loads(contents)["branches"]
                if not isinstance(raw, dict):
                    raise ValueError("branches must be an object")
                branches = {key: _decode(project, key, value) for key, value in raw.items()}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise IntegrationError(f"{project.name}/{branch}: invalid registry {path}: {exc}") from exc
        yield path, branches


def _save(path: Path, branches: dict[str, IntegrationBranch]) -> None:
    temporary = path.with_suffix(".json.tmp")
    payload = {"branches": {key: asdict(entry) for key, entry in branches.items()}}
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _replace_with_retry(temporary, path)


def create(config: Config, project_name: str, milestone: str, *, by: str) -> IntegrationBranch:
    project = config.project(project_name)
    branch = branch_for(project, milestone)
    with _branch_lock(config, project, branch), _registry(config, project, branch) as (path, branches):
        if is_protected(config, project, branch):
            raise IntegrationError(f"{project.name}/{branch}: protected branch")
        if branch in branches:
            if branches[branch].state == "closed":
                raise IntegrationError(f"{project.name}/{branch}: integration branch is closed")
            return branches[branch]
        try:
            # worktree add -b rejects existing branches, including a ref created concurrently.
            wt = create_worktree(project.repo, project.worktree_root / "_integration",
                                 branch.replace("/", "-"), f"refs/heads/{project.base_branch}", branch)
            entry = IntegrationBranch(project.name, milestone, branch, project.base_branch,
                                      wt.base_commit, str(wt.path), now_iso(), by)
            branches[branch] = entry
            try:
                _save(path, branches)
            except OSError:
                git(["worktree", "remove", str(wt.path)], wt.repo)
                git(["update-ref", "-d", f"refs/heads/{branch}", wt.base_commit], wt.repo)
                raise
        except (OSError, WorktreeError) as exc:
            raise IntegrationError(f"{project.name}/{branch}: {exc}") from exc
        return entry


def get(config: Config, project: str | Project, branch: str, *,
        abort: threading.Event | None = None) -> IntegrationBranch | None:
    with _registry(config, _project(config, project), branch, abort=abort) as (_, branches):
        return branches.get(branch)


def list_branches(config: Config, project: str | Project | None = None) -> list[IntegrationBranch]:
    projects = config.projects.values() if project is None else [_project(config, project)]
    result: list[IntegrationBranch] = []
    for item in projects:
        with _registry(config, item) as (_, branches):
            result.extend(branches.values())
    return result


def close(config: Config, project: str | Project, branch: str, *, by: str) -> IntegrationBranch:
    project = _project(config, project)
    with _branch_lock(config, project, branch), _registry(config, project, branch) as (path, branches):
        if branch not in branches:
            raise IntegrationError(f"{project.name}/{branch}: unregistered integration branch")
        entry = branches[branch]
        entry.state = "closed"
        _save(path, branches)
        return entry


def assert_auto_merge_allowed(config: Config, project: str | Project, branch: str) -> IntegrationBranch:
    project = _project(config, project)
    entry = get(config, project, branch)
    label = f"{project.name}/{branch}"
    if is_protected(config, project, branch):
        raise IntegrationError(f"{label}: protected branch")
    if entry is None or entry.state != "active":
        raise IntegrationError(f"{label}: integration branch is unregistered or closed")
    target = Path(entry.worktree)
    ref = f"refs/heads/{branch}"
    try:
        verify_branch_name(project.repo, branch, "integration branch")
        git(["show-ref", "--verify", ref], project.repo)
        open_worktree(project.repo, target, branch, entry.base_commit)
        checkout = branch_checkout(project.repo, branch)
        if (checkout is None or checkout.resolve() != target.resolve()
                or git(["symbolic-ref", "HEAD"], target).strip() != ref):
            raise IntegrationError(f"{label}: expected branch checked out at {target}")
    except (OSError, ValueError, WorktreeError) as exc:
        raise IntegrationError(f"{label}: {exc}") from exc
    return entry


def _check_target(config: Config, project: Project, branch: str, target: Path, tip: str) -> None:
    entry = assert_auto_merge_allowed(config, project, branch)
    # Check the original directory as well. A replacement registration must
    # never authorize a reset in the checkout where verification started.
    if (Path(entry.worktree) != target
            or git(["symbolic-ref", "-q", "HEAD"], target, check=False).strip() != f"refs/heads/{branch}"
            or git(["rev-parse", "HEAD"], target).strip() != tip):
        raise IntegrationError(f"{project.name}/{branch}: integration checkout or tip changed at {target}")


def _verify(config: Config, project: Project, target: Path, out: Path,
            logs: list[str], *, on_result: Callable[[runner.CheckResult], None] | None = None,
            abort: threading.Event | None = None) -> tuple[str, str, str] | None:
    """Return the first failed step, its log and diagnostic."""
    def check(spec: CheckSpec) -> tuple[str, str, str] | None:
        name = spec.name
        stem = "verify." + quote(name, safe="")
        log = out / (stem + ".log")
        index = 1
        used = set(map(Path, logs))
        while log in used or (spec.retry and log.with_suffix(".retry.log") in used):
            index += 1
            log = out / f"{stem}.{index}.log"

        def attempt(path: Path) -> runner.CheckResult:
            logs.append(str(path))
            return runner.run_check(spec, target, path, abort=abort)

        try:
            run_result = runner.run_with_retry(spec, log, attempt, stopped=abort.is_set if abort else None)
            if on_result is not None:
                on_result(run_result)
            if not run_result.ok:
                failed = "failed twice" if run_result.first_failure else "failed"
                return name, str(run_result.log_path), f"{name} {failed} (exit {run_result.exit_code})"
        except Exception as exc:
            # A command that cannot start or whose output cannot be evaluated
            # also invalidates the merge.
            return name, logs[-1], str(exc)
        return None

    if project.prepare:
        log = out / "verify.prepare.log"
        try:
            result = prepare.run(project.prepare, in_place(target), log, abort=abort)
            logs.extend(str(step.log_path) for step in result.steps)
            if not result.ok:
                if result.steps:
                    log = result.steps[-1].log_path
                return "prepare", str(log), f"{result.error}\n{result.tail()}".rstrip()
        except Exception as exc:
            return "prepare", str(log), str(exc)

    for group in runner.check_groups(project.checks_for()):
        first = group[0]
        try:
            lock = (FileLock(test_lock_path(config.server.data_dir, project.name), timeout=None, abort=abort)
                    if first.exclusive else nullcontext())
            with lock as held:
                for spec in group:
                    if (held and not held.acquired) or (abort and abort.is_set()):
                        return spec.name, "", "verification interrupted"
                    failure = check(spec)
                    if failure:
                        return failure
        except LockError as exc:
            log = out / "verify.tests-lock.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(str(exc), encoding="utf-8")
            logs.append(str(log))
            return first.name, str(log), str(exc)
    return None


def _reuse(config: Config, project: Project, target: Path, merged: str,
           record: TaskRecord | None = None) -> dict[str, Any] | None:
    try:
        # Check a flaky task again even if another run cached the same tree.
        if record and any(event.get("flaky") and event.get("round") == record.round
                          for event in record.events.read({"check"})):
            return None
        tree = git(["rev-parse", f"{merged}^{{tree}}"], target).strip()
        digest = prepare.digest(project.prepare, target)
        prior = verified.find(config.server.data_dir, project.name, tree, project.check_list(), digest)
    except (OSError, WorktreeError, ValueError, TypeError):
        return None
    if prior is None:
        return None
    return dict(task=prior.task, round=prior.round, ts=prior.ts)


def _record_verification(config: Config, project: Project, target: Path, task: str,
                         round_number: int, source: Literal["integration", "baseline"]) -> None:
    try:
        if git(["status", "--porcelain"], target):
            return
        tree = git(["rev-parse", "HEAD^{tree}"], target).strip()
        digest = prepare.digest(project.prepare, target)
        verified.write(config.server.data_dir, project.name, tree, project.check_list(), digest,
                       task=task, round=round_number, source=source)
    except Exception as exc:
        logging.warning("Could not record integration verification for %s: %s", task, exc)


@dataclass
class BaselineResult:
    ok: bool
    check: str | None = None
    log: str | None = None
    message: str = ""
    reused_from: dict[str, Any] | None = None
    flaky: bool = False


def verify_baseline(config: Config, project_name: str, branch: str, out: Path, *,
                    abort: threading.Event) -> BaselineResult:
    """Check the registered starting tree without merging or resetting anything."""
    project = config.project(project_name)
    with _branch_lock(config, project, branch, abort=abort) as lock:
        if not lock.acquired:
            return BaselineResult(False, message="verification interrupted")
        entry = assert_auto_merge_allowed(config, project, branch)
        target = Path(entry.worktree)
        tip = git(["rev-parse", "HEAD"], target).strip()
        if git(["status", "--porcelain", "--untracked-files=no"], target):
            return BaselineResult(False, "worktree", message=f"Dirty integration worktree at {target}")
        prior = _reuse(config, project, target, tip)
        if prior:
            return BaselineResult(True, reused_from=prior)

        logs: list[str] = []
        results: list[runner.CheckResult] = []
        failure = _verify(config, project, target, out, logs, on_result=results.append, abort=abort)
        if failure:
            check, log, message = failure
            return BaselineResult(False, check, log or None, message)
        if abort.is_set():
            return BaselineResult(False, message="verification interrupted")
        _check_target(config, project, branch, target, tip)
        flaky = any(result.flaky for result in results)
        if not flaky:
            _record_verification(config, project, target, entry.milestone, 0, "baseline")
        return BaselineResult(True, results[-1].name if results else "prepare" if logs else None,
                              logs[-1] if logs else None, flaky=flaky)


def _fail(record: TaskRecord, branch: str, reason: str, *, rollback_failed: bool = False, **details: str) -> None:
    record.transition(State.FAILED, reason=reason, rollback_failed=rollback_failed)
    record.events.append("error", None, branch=branch, reason=reason, **details)
    (record.dir / "report.md").write_text(ops.task_report(record), encoding="utf-8")


def merge_task(config: Config, store: TaskStore, task_id: str, *, by: str = "autopilot",
               verify: bool = True, reuse: bool = False) -> IntegrationResult:
    record = ops._load(store, task_id)
    project = config.project(record.meta["project"])
    branch = record.meta.get("base_branch")
    if not branch:
        raise IntegrationError(f"{project.name}/{branch}: {task_id} has no recorded base_branch")
    label = f"{project.name}/{branch}: {task_id}"
    # Human approve/merge/abort also use the queue lock. They must not act on
    # the intermediate approved state while verification can still undo the merge.
    with _branch_lock(config, project, branch), ops._changing_queue(config):
        record = ops._load(store, task_id)
        if (record.state != State.AWAITING_HUMAN or record.meta.get("base_branch") != branch
                or record.meta["project"] != project.name):
            raise IntegrationError(f"{label}: expected awaiting_human on the recorded base branch")
        reviews = record.events.read({"review"})
        if not reviews or reviews[-1].get("verdict") != "pass":
            raise IntegrationError(f"{label}: latest review must pass")
        entry = assert_auto_merge_allowed(config, project, branch)
        target = Path(entry.worktree)
        pre = git(["rev-parse", "HEAD"], target).strip()
        if git(["status", "--porcelain", "--untracked-files=no"], target):
            raise IntegrationError(f"{label}: dirty integration worktree {target}")
        wt = ops._approval_worktree(project, record)
        if wt.branch == branch or wt.path.resolve() in (target.resolve(), project.repo.resolve()):
            raise IntegrationError(f"{label}: expected a separate task worktree and branch")
        ops._approve_locked(config, record, keep_worktree=True, by=by, human=False)
        commit = record.meta["commit"]
        method = project.merge_method
        logs: list[str] = []
        try:
            if git(["rev-parse", "--verify", f"refs/heads/{wt.branch}"], wt.repo).strip() != commit:
                raise IntegrationError(f"{label}: task tip differs from approved commit")
            if method == "rebase":
                commit = ops._rebase_approval(record, wt, branch, commit, record.dir / "approved.patch",
                                              export_commit_patch, project.worktree_root)
            _check_target(config, project, branch, target, pre)
            _, merged = _merge_into_checkout(target, wt.branch, branch,
                                             method="ff-only" if method == "rebase" else method,
                                             message=f"{task_id}: {record.meta['title']}")
        except WorktreeError as exc:
            # A failed abort can leave conflicts in the index without moving HEAD.
            _check_target(config, project, branch, target, pre)
            message = str(exc)
            rollback_problem = ""
            try:
                if git(["status", "--porcelain", "--untracked-files=no"], target):
                    rollback_problem = "integration checkout is still dirty"
            except WorktreeError as status_error:
                rollback_problem = f"could not check integration checkout status: {status_error}"
            if rollback_problem:
                message += f"; could not roll back {target} to {pre}: {rollback_problem}"
            reason = "integration_conflict"
            _fail(record, branch, reason, rollback_failed=bool(rollback_problem), message=message)
            return IntegrationResult(task_id, branch, commit, None, False, False, reason, logs)

        reused_from = _reuse(config, project, target, merged, record) if verify and reuse else None
        run_checks = verify and reused_from is None
        flaky = False

        def record_check(result: runner.CheckResult) -> None:
            nonlocal flaky
            flaky |= result.flaky
            record.events.append("check", round=record.round, source="integration", **result.event_fields())

        failure = None
        if run_checks:
            failure = _verify(config, project, target, record.dir / "integration", logs, on_result=record_check)
        if failure:
            step, log, message = failure
            rollback_failed = False
            try:
                _check_target(config, project, branch, target, merged)
                git(["reset", "--hard", pre], target)
            except (IntegrationError, WorktreeError, LockError) as exc:
                rollback_failed = True
                message += f"; could not roll back {target} to {pre}: {exc}"
            reason = "integration_verify_failed"
            _fail(record, branch, reason, rollback_failed=rollback_failed, step=step, log=log, message=message)
            return IntegrationResult(task_id, branch, commit, merged, False, False, reason, logs)

        _check_target(config, project, branch, target, merged)
        if run_checks and not flaky:
            _record_verification(config, project, target, record.id, record.round, "integration")
        record.update(merged=True, merge_commit=merged, merged_via=method, merge_dir=str(target),
                      integration_branch=branch, branch_delete_pending=False)
        record.transition(State.MERGED, commit=commit, merged=True)
        event = record.events.append("merge", by=by, source="integration", base=branch, commit=commit,
                                     merge_commit=merged, method=method, verified=verify, reused_from=reused_from)
        with _registry(config, project, branch) as (path, branches):
            branches[branch].merges.append(dict(task=task_id, commit=commit, merge_commit=merged,
                                                verified=verify, ts=event["ts"], reused_from=reused_from))
            _save(path, branches)
        ops._approval_cleanup(config, project, record, wt, [], remove_worktree, ops.sandbox_delete)
        (record.dir / "report.md").write_text(ops.task_report(record), encoding="utf-8")
        return IntegrationResult(task_id, branch, commit, merged, verify, True, None, logs, reused_from)


def _merge_into_checkout(repo: Path, branch: str, base: str, *, method: str, message: str) -> tuple[Path, str]:
    target = check_merge_target(repo, base)
    return target, merge_into_base(repo, branch, base, method=method, message=message)


def milestone_branch(config: Config, project: str, milestone: str) -> str:
    if project in config.projects:
        for entry in list_branches(config, project):
            if entry.milestone == milestone:
                return entry.branch
    raise UnknownIntegration(f"{project}/{milestone}: no registered integration branch")


def plan_items(plan: Plan, milestone: str, store: TaskStore) -> list[dict[str, Any]]:
    items = []
    for item in plan.items:
        if item.milestone != milestone:
            continue
        record = store.load(item.id) if store.exists(item.id) else None
        if record and record.meta["project"] != plan.project:
            record = None
        items.append(dict(id=item.id, title=item.title or (record.meta["title"] if record else item.id),
                          state=record.state.value if record else "planned"))
    return items


def acceptance(config: Config, store: TaskStore, project: str, branch: str) -> dict[str, Any]:
    from orch import autopilot

    settings = config.project(project)
    entry = get(config, project, branch)
    if entry is None:
        raise UnknownIntegration(f"{project}/{branch}: unregistered integration branch")
    repo, base = settings.repo, entry.base_branch
    if entry.accepted:
        commit = entry.accepted["merge_commit"]
        base_ref, ref = f"{commit}^1", f"{commit}^2"
    else:
        ref = f"refs/heads/{branch}"
        if not git(["show-ref", "--verify", "--hash", ref], repo, check=False).strip():
            raise UnknownIntegration(f"{project}/{branch}: missing integration branch")
        base_ref = f"refs/heads/{base}"
    blocking = []
    if entry.state != "active":
        blocking.append(f"Integration branch is {entry.state}")
    run = next((r for r in autopilot.list_runs(config, project) if r["milestone"] == entry.milestone), None)
    if run:
        run["alive"] = autopilot._alive(run)
        if run["status"] in {"running", "stopping"} and run["alive"]:
            blocking.append(f"Autopilot is {run['status']}")

    _, _, problem = ops._merge_readiness(repo, base)
    if problem:
        blocking.append(problem)
    history: str | None
    try:
        span = f"{base_ref}...{ref}"
        history = git(["log", "-201", "--format=%H%x09%s", f"{base_ref}..{ref}", "--"], repo)
        diffstat = git(["diff", "--stat", span, "--"], repo)
        files = git(["diff", "--name-only", "-z", span, "--"], repo).count("\0")
    except WorktreeError as exc:
        if entry.accepted or git(["show-ref", "--verify", "--hash", base_ref], repo, check=False).strip():
            raise IntegrationError(f"{project}/{branch}: {exc}") from exc
        blocking.append(f"Missing base branch {base}")
        history, diffstat, files = None, "", 0
    commits = []
    for line in (history or "").split("\n"):
        if line:
            sha, _, subject = line.partition("\t")
            commits.append(dict(sha=sha, subject=subject))
    if not commits and history is not None:
        blocking.append(f"No commits beyond {base}")

    tasks = []
    for merge in entry.merges:
        record = store.load(merge["task"])
        notes = record.dir / "planner_notes.md"
        reviews = record.events.read({"review"})
        tasks.append(dict(task=record.id, title=record.meta["title"], commit=merge["commit"],
                          merge_commit=merge["merge_commit"], verified=merge["verified"],
                          reused_from=merge["reused_from"],
                          review_rounds=record.meta.get("review_rounds", 0),
                          last_review_verdict=reviews[-1].get("verdict") if reviews else None,
                          notes_path=str(notes) if notes.is_file() else None,
                          tokens_billable=record.meta.get("tokens_billable", 0)))
    plan = load_plan(settings.plan_path)
    if plan.project != project:
        raise IntegrationError(f"{settings.plan_path}: expected project {project}")
    items = plan_items(plan, entry.milestone, store)
    incomplete = [item["id"] for item in items if item["state"] != State.MERGED]
    warning = ("Warning: the latest merge reused verification. Checks were not rerun on this branch."
               if tasks and tasks[-1]["reused_from"] else None)
    return dict(project=project, milestone=entry.milestone, branch=branch, base_branch=base,
                state=entry.state, accepted=entry.accepted, run=run, commits=commits[:200],
                truncated=len(commits) > 200, diffstat=diffstat, files_changed=files, tasks=tasks,
                plan_items=items, ready=not blocking and not incomplete, blocking=blocking, incomplete=incomplete,
                warning=warning)


def _delete_accepted_branch(config: Config, project: Project, branch: str, commit: str,
                            deleted: list[str], *, squash_tip: str | None = None) -> None:
    repo = project.repo
    verify_branch_name(repo, branch, "recorded branch")
    if is_protected(config, project, branch):
        raise WorktreeError(f"{branch}: protected branch")
    tip = git(["branch", "--list", "--format=%(objectname)", "--", branch], repo).strip()
    if not tip:
        return
    if squash_tip is not None:
        if tip != squash_tip:
            raise WorktreeError(f"{branch}: tip differs from recorded squash source {squash_tip}")
    elif not ops._ancestor(repo, tip, commit):
        raise WorktreeError(f"{branch}: tip is not merged into {commit}")
    if checkout := branch_checkout(repo, branch):
        raise WorktreeError(f"{branch}: checked out in {checkout}")
    # Refuse deletion if the branch moved after the ancestry check.
    git(["update-ref", "--no-deref", "-d", f"refs/heads/{branch}", tip], repo)
    deleted.append(branch)


def _cleanup_accepted(config: Config, store: TaskStore, project: Project, entry: IntegrationBranch,
                      commit: str, deleted: list[str], warnings: list[str]) -> None:
    try:
        records = store.list()
    except Exception as exc:
        warnings.append(f"{entry.branch}: cannot check task records: {exc}")
        return

    # Human merges into the integration branch are recorded on the task only.
    registered = {merge["task"]: merge for merge in entry.merges}
    for record in records:
        meta = record.meta
        merge = registered.get(record.id)
        if meta.get("branch_deleted"):
            continue
        if merge is None and meta.get("base_branch") != entry.branch:
            continue
        branch = meta.get("branch")
        try:
            if record.state != State.MERGED or meta["project"] != project.name:
                if merge is None:
                    continue
                raise WorktreeError(f"{branch}: task does not match the registered project or state")
            if merge and (meta.get("integration_branch") != entry.branch or meta.get("commit") != merge["commit"]):
                raise WorktreeError(f"{branch}: task does not match the recorded integration merge")
            if (not branch or branch in (entry.branch, entry.base_branch) or not meta.get("base_commit")
                    or not meta.get("repo") or Path(meta["repo"]).resolve() != project.repo.resolve()
                    or (meta.get("worktree") and Path(meta["worktree"]).resolve() == project.repo.resolve())):
                raise WorktreeError(f"{branch}: cannot verify a separate task branch in {project.repo}")
            squash_tip = None
            if meta.get("merged_via") == "squash":
                source = merge or meta
                squash_tip = source.get("commit")
                squash_commit = source.get("merge_commit")
                if not squash_tip or not squash_commit or not ops._ancestor(project.repo, squash_commit, commit):
                    raise WorktreeError(f"{branch}: cannot verify squash commit in the accepted merge")
            _delete_accepted_branch(config, project, branch, commit, deleted, squash_tip=squash_tip)
            record.update(branch_deleted=True, branch_delete_pending=False)
        except Exception as exc:
            warnings.append(f"{record.id}: {exc}")

    try:
        for record in records:
            if record.meta.get("base_branch") != entry.branch or record.state in (State.MERGED, State.ABANDONED):
                continue
            owner = config.projects.get(record.meta["project"])
            repo = record.meta.get("repo") or (owner.repo if owner else None)
            if repo is None or Path(repo).resolve() == project.repo.resolve():
                raise WorktreeError(f"{entry.branch}: still needed by unfinished task {record.id}")
        _delete_accepted_branch(config, project, entry.branch, commit, deleted)
    except Exception as exc:
        warnings.append(str(exc))


def accept(config: Config, store: TaskStore, project: str, branch: str, *, by: str,
           partial: bool = False) -> dict[str, Any]:
    from orch import autopilot

    settings = config.project(project)
    with _branch_lock(config, settings, branch), ops._changing_queue(config):
        view = acceptance(config, store, project, branch)
        reasons = list(view["blocking"])
        if view["incomplete"] and not partial:
            reasons.append("Incomplete milestone tasks: " + ", ".join(view["incomplete"]))
        if reasons:
            raise IntegrationError("; ".join(reasons))
        milestone, base = view["milestone"], view["base_branch"]
        with _registry(config, settings, branch) as (path, branches):
            entry = branches[branch]
            try:
                target, commit = _merge_into_checkout(settings.repo, branch, base, method="merge-commit",
                                                      message=f"Accept {milestone}: merge {branch}")
            except WorktreeError as exc:
                raise IntegrationError(f"{project}/{branch}: {exc}") from exc
            entry.state = "closed"
            entry.accepted = dict(by=by, merge_commit=commit, ts=now_iso(), partial=partial)
            _save(path, branches)
        for task in view["tasks"]:
            store.load(task["task"]).events.append("merge", by=by, source="acceptance", base=base,
                                                   branch=branch, merge_commit=commit)
        if view["run"]:
            directory = autopilot.run_directory(config, project, milestone)
            EventLog(directory / "events.jsonl", milestone).append("autopilot", step="accepted",
                                                                   by=by, merge_commit=commit, partial=partial)
        deleted: list[str] = []
        warnings: list[str] = []
        # Preserve local changes if Git refuses to remove the integration checkout.
        try:
            checkout = branch_checkout(settings.repo, branch)
            if checkout and checkout.resolve() == Path(entry.worktree).resolve():
                git(["worktree", "remove", str(checkout)], settings.repo)
        except (OSError, WorktreeError) as exc:
            warnings.append(str(exc))
        if settings.delete_branch_after_merge:
            _cleanup_accepted(config, store, settings, entry, commit, deleted, warnings)
        return dict(merge_commit=commit, merge_dir=str(target), deleted_branches=deleted, warnings=warnings)
