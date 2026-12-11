"""Milestone integration branches and verified automatic merges."""

from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
from typing import Iterator, Literal
from urllib.parse import quote

from orch import ops, runner
from orch.config import BuildSpec, Config, Project, TestSpec
from orch.events import now_iso
from orch.locks import FileLock, LockError, test_lock_path
from orch.states import State
from orch.store import TaskRecord, TaskStore, _replace_with_retry
from orch.worktree import (
    WorktreeError, branch_checkout, create_worktree, export_commit_patch, git,
    merge_into_base, open_worktree, remove_worktree, verify_branch_name,
)


class IntegrationError(Exception):
    """Integration policy, registration or checkout validation failed."""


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


def _project(config: Config, project: str | Project) -> Project:
    return config.project(project if isinstance(project, str) else project.name)


def branch_for(project: Project, milestone: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "-", milestone.lower()).strip("-")
    branch = project.integration_prefix + slug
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


def _branch_lock(config: Config, project: Project, branch: str) -> FileLock:
    registry = _registry_path(config, project)
    safe = quote(branch.replace("/", "-"), safe="")
    return FileLock(registry.with_name(f"{registry.stem}.{safe}.lock"), timeout=None)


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
    datetime.fromisoformat(entry.created)
    for merge in entry.merges:
        if (not isinstance(merge, dict) or type(merge["verified"]) is not bool
                or not all(isinstance(merge[k], str) for k in ("task", "commit", "merge_commit", "ts"))):
            raise ValueError(f"invalid merge record for {key!r}")
        datetime.fromisoformat(merge["ts"])
    return entry


@contextmanager
def _registry(config: Config, project: Project, branch: str = "*",
              ) -> Iterator[tuple[Path, dict[str, IntegrationBranch]]]:
    path = _registry_path(config, project)
    with FileLock(path.with_suffix(".lock"), timeout=None):
        try:
            try:
                contents = path.read_text(encoding="utf-8-sig")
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


def get(config: Config, project: str | Project, branch: str) -> IntegrationBranch | None:
    with _registry(config, _project(config, project), branch) as (_, branches):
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
            logs: list[str]) -> tuple[str, str, str] | None:
    """Return the first failed step, its log and diagnostic."""
    def check(name: str, spec: BuildSpec | TestSpec) -> tuple[str, str, str] | None:
        stem = "verify." + quote(name, safe="")
        log = out / (stem + ".log")
        index = 1
        while log in map(Path, logs):
            index += 1
            log = out / f"{stem}.{index}.log"
        logs.append(str(log))
        try:
            run_result: runner.BuildResult | runner.TestResult
            if isinstance(spec, BuildSpec):
                run_result = runner.run_build(spec, target, log)
            else:
                run_result = runner.run_test(spec, target, log)
            if not run_result.ok:
                return name, str(log), f"{name} failed (exit {run_result.exit_code})"
        except Exception as exc:
            # A command that cannot start or whose output cannot be evaluated
            # also invalidates the merge.
            return name, str(log), str(exc)
        return None

    if project.build:
        failure = check("build", project.build)
        if failure:
            return failure
    failure = None
    lock = (FileLock(test_lock_path(config.server.data_dir, project.name), timeout=None)
            if project.tests and project.exclusive_tests else nullcontext())
    try:
        with lock:
            for test in project.tests:
                problem = check(test.name, test)
                failure = failure or problem
    except LockError as exc:
        log = out / "verify.tests-lock.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(str(exc), encoding="utf-8")
        logs.append(str(log))
        return "tests", str(log), str(exc)
    return failure


def _fail(record: TaskRecord, branch: str, reason: str, **details: str) -> None:
    record.transition(State.FAILED, reason=reason)
    record.events.append("error", None, branch=branch, reason=reason, **details)
    (record.dir / "report.md").write_text(ops.task_report(record), encoding="utf-8")


def merge_task(config: Config, store: TaskStore, task_id: str, *, by: str = "autopilot",
               verify: bool = True) -> IntegrationResult:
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
            merged = merge_into_base(target, wt.branch, branch,
                                     method="ff-only" if method == "rebase" else method,
                                     message=f"{task_id}: {record.meta['title']}")
        except WorktreeError as exc:
            # merge_into_base and rebase_task abort their own in-progress operations.
            _check_target(config, project, branch, target, pre)
            reason = "integration_conflict"
            _fail(record, branch, reason, message=str(exc))
            return IntegrationResult(task_id, branch, commit, None, False, False, reason, logs)

        failure = _verify(config, project, target, record.dir / "integration", logs) if verify else None
        if failure:
            step, log, message = failure
            try:
                _check_target(config, project, branch, target, merged)
                git(["reset", "--hard", pre], target)
            except (IntegrationError, WorktreeError, LockError) as exc:
                message += f"; could not roll back {target} to {pre}: {exc}"
            reason = "integration_verify_failed"
            _fail(record, branch, reason, step=step, log=log, message=message)
            return IntegrationResult(task_id, branch, commit, merged, False, False, reason, logs)

        _check_target(config, project, branch, target, merged)
        record.update(merged=True, merge_commit=merged, merged_via=method, merge_dir=str(target),
                      integration_branch=branch, branch_delete_pending=project.delete_branch_after_merge)
        record.transition(State.MERGED, commit=commit, merged=True)
        event = record.events.append("merge", by=by, source="integration", base=branch, commit=commit,
                                     merge_commit=merged, method=method, verified=verify)
        with _registry(config, project, branch) as (path, branches):
            branches[branch].merges.append(dict(task=task_id, commit=commit, merge_commit=merged,
                                                verified=verify, ts=event["ts"]))
            _save(path, branches)
        ops._approval_cleanup(config, project, record, wt, [], remove_worktree, ops.sandbox_delete)
        ops._finish_branch_cleanup(project, record)
        (record.dir / "report.md").write_text(ops.task_report(record), encoding="utf-8")
        return IntegrationResult(task_id, branch, commit, merged, verify, True, None, logs)
