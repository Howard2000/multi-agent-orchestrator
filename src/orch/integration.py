"""Milestone integration branches and verified automatic merges."""

from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import threading
from typing import Any, Iterator, Literal
from urllib.parse import quote

import psutil

from orch import onboarding, open_issues, ops, pipeline, prepare, proc, runner, verified
from orch.config import CheckSpec, Config, Project
from orch.events import EventLog, now_iso
from orch.locks import FileLock, LockError, read_text_with_retry, test_lock_path
from orch.plan.model import Plan, load_plan
from orch.states import State
from orch.store import TaskRecord, TaskStore, _replace_with_retry
from orch.worktree import (
    Worktree, WorktreeError, branch_checkout, changed_entries, check_merge_target, create_worktree, export_commit_patch,
    git, glob_match, in_place, merge_detached, merge_into_base, open_worktree, verify_branch_name,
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
    busy: dict[str, Any] | None = None
    checked: dict[str, Any] | None = None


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
    if entry.checked is not None:
        if not isinstance(entry.checked, dict) or not all(isinstance(entry.checked[k], str)
                                                        for k in ("commit", "key", "ts")):
            raise ValueError(f"invalid verification for {key!r}")
        datetime.fromisoformat(entry.checked["ts"])
    if entry.busy is not None:
        if not isinstance(entry.busy, dict) or not isinstance(entry.busy.setdefault("children", []), list):
            raise ValueError(f"invalid checkout activity for {key!r}")
        for child in entry.busy["children"]:
            if (not isinstance(child, dict) or type(child["pid"]) is not int or child["pid"] <= 0
                    or (child["created"] is not None and type(child["created"]) not in (float, int))):
                raise ValueError(f"invalid checkout process for {key!r}")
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


def assert_auto_merge_allowed(config: Config, project: str | Project, branch: str, *,
                              detached_ok: bool = False) -> IntegrationBranch:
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
        current = git(["symbolic-ref", "-q", "HEAD"], target, check=False).strip()
        attached = current == ref and checkout is not None and checkout.resolve() == target.resolve()
        if not attached and not (detached_ok and not current and checkout is None and entry.busy is not None):
            raise IntegrationError(f"{label}: expected branch checked out at {target}")
    except (OSError, ValueError, WorktreeError) as exc:
        raise IntegrationError(f"{label}: {exc}") from exc
    return entry


def _tip(project: Project, branch: str) -> str:
    try:
        return git(["rev-parse", "--verify", f"refs/heads/{branch}"], project.repo).strip()
    except WorktreeError as exc:
        raise IntegrationError(f"{project.name}/{branch}: cannot read branch tip: {exc}") from exc


def _check_target(config: Config, project: Project, branch: str, target: Path, tip: str, *,
                  detached: str | None = None) -> None:
    entry = assert_auto_merge_allowed(config, project, branch, detached_ok=detached is not None)
    if (Path(entry.worktree) != target or entry.busy is None or _tip(project, branch) != tip
            or git(["rev-parse", "HEAD"], target).strip() != (detached or tip)
            or (detached and git(["branch", "--show-current"], target).strip())):
        raise IntegrationError(f"{project.name}/{branch}: integration checkout or tip changed at {target}")


def _stop_children(busy: dict[str, Any]) -> None:
    for child in busy["children"]:
        pid = child["pid"]
        try:
            proc.stop_tree(pid, created=child["created"])
        except (proc.ProcError, psutil.Error, OSError) as exc:
            raise IntegrationError(f"Cannot stop integration process {pid}: {exc}") from exc


@dataclass
class _Checkout:
    config: Config
    project: Project
    entry: IntegrationBranch

    @property
    def target(self) -> Path:
        return Path(self.entry.worktree)

    def save(self) -> None:
        branch = self.entry.branch
        with _registry(self.config, self.project, branch) as (path, branches):
            current = branches.get(branch)
            if not current or current.worktree != self.entry.worktree or current.state != "active":
                raise IntegrationError(f"{branch}: integration registration changed")
            current.busy = self.entry.busy
            current.checked = self.entry.checked
            _save(path, branches)

    def spawned(self, pid: int) -> None:
        assert self.entry.busy is not None
        self.entry.busy["children"].append(dict(pid=pid, created=proc.process_created(pid)))
        self.save()

    def _interrupted_prepare(self) -> Path:
        """Persist candidate-relative names before a switch can change their meaning."""
        pending = prepare.interruption_path(self.target)
        marker = pending.with_name("orch-prepare-leftovers.json")
        if pending.exists():
            changes = prepare.interrupted(in_place(self.target), pending)
            if changes:
                tracked = git(["ls-tree", "-r", "-z", "--name-only", changes.head], self.target)
                names = sorted(set(changes.paths).difference(tracked.split("\0")))
                if names:
                    temporary = marker.with_suffix(".tmp")
                    temporary.write_text(json.dumps(names), encoding="utf-8")
                    temporary.replace(marker)
                pending.unlink()
        return marker

    def _check_leftovers(self, marker: Path) -> None:
        try:
            names = json.loads(marker.read_text(encoding="utf-8-sig"))
            if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                raise ValueError
        except FileNotFoundError:
            return
        except ValueError as exc:
            raise IntegrationError(f"{marker}: invalid prepare leftovers") from exc
        # The restored branch may itself own a path absent from the candidate.
        tracked = set(git(["ls-tree", "-r", "-z", "--name-only", "HEAD"], self.target).split("\0"))
        remaining = [name for name in names if name not in tracked
                     and ((self.target / name).exists() or (self.target / name).is_symlink())]
        if remaining:
            raise IntegrationError(f"{self.target}: remove files left by interrupted preparation: {', '.join(remaining)}")
        marker.unlink()

    def restore(self) -> None:
        if self.entry.busy is None:
            self._check_leftovers(self._interrupted_prepare())
            return
        branch, target = self.entry.branch, self.target
        entry = assert_auto_merge_allowed(self.config, self.project, branch, detached_ok=True)
        if Path(entry.worktree) != target or entry.busy is None:
            raise IntegrationError(f"{branch}: integration registration changed")
        leftovers = self._interrupted_prepare()
        git_dir = Path(git(["rev-parse", "--absolute-git-dir"], target).strip())
        for name in ("rebase-merge", "rebase-apply"):
            if (git_dir / name).is_dir():
                # A rebase started on a branch could rewind it on abort.
                head = (git_dir / name / "head-name").read_text(encoding="utf-8-sig").strip()
                if head != "detached HEAD":
                    raise IntegrationError(f"{target}: unexpected rebase of {head}")
                git(["rebase", "--abort"], target, on_spawn=self.spawned)
        if (git_dir / "MERGE_HEAD").exists():
            git(["merge", "--abort"], target, on_spawn=self.spawned)
        if (not git(["branch", "--show-current"], target).strip()
                or git(["status", "--porcelain", "--untracked-files=no"], target)):
            git(["switch", "--discard-changes", branch], target, on_spawn=self.spawned)
        if git(["symbolic-ref", "-q", "HEAD"], target).strip() != f"refs/heads/{branch}":
            raise IntegrationError(f"{target}: could not attach to {branch}")
        if git(["status", "--porcelain", "--untracked-files=no"], target):
            raise IntegrationError(f"{branch}: dirty integration worktree {target}")
        self.entry.busy = None
        self.save()
        self._check_leftovers(leftovers)


@contextmanager
def _checkout(config: Config, project: Project, branch: str) -> Iterator[_Checkout]:
    """Caller holds the branch lock. Only an owned checkout may be restored."""
    try:
        entry = get(config, project, branch)
        if entry and entry.busy is not None:
            _stop_children(entry.busy)
        else:
            entry = assert_auto_merge_allowed(config, project, branch)
        checkout = _Checkout(config, project, entry)
        checkout.restore()
        if git(["status", "--porcelain", "--untracked-files=no"], checkout.target):
            raise IntegrationError(f"{project.name}/{branch}: dirty integration worktree {checkout.target}")
        entry.busy = dict(children=[])
        checkout.save()
        try:
            yield checkout
        finally:
            _stop_children(entry.busy)
            checkout.restore()
    except (WorktreeError, LockError, OSError) as exc:
        raise IntegrationError(f"{project.name}/{branch}: {exc}") from exc


def _log_path(out: Path, stem: str, logs: list[str]) -> Path:
    index = 1
    path = out / f"{stem}.log"
    while path.exists() or path.with_suffix(".retry.log").exists() or str(path) in logs:
        index += 1
        path = out / f"{stem}.{index}.log"
    return path


def _verify(config: Config, project: Project, target: Path, out: Path,
            logs: list[str], *, on_result: Callable[[runner.CheckResult], None] | None = None,
            on_spawn: Callable[[int], None] | None = None,
            abort: threading.Event | None = None, requested: tuple[str, ...] = ()) -> tuple[str, str, str] | None:
    """Return the first failed step, its log and diagnostic."""
    def check(spec: CheckSpec) -> tuple[str, str, str] | None:
        name = spec.name
        stem = "verify." + quote(name, safe="")
        log = _log_path(out, stem, logs)

        def attempt(path: Path) -> runner.CheckResult:
            logs.append(str(path))
            return runner.run_check(spec, target, path, abort=abort, on_spawn=on_spawn)

        try:
            run_result = runner.run_with_retry(spec, log, attempt, stopped=abort.is_set if abort else None)
        except Exception as exc:
            # A command that cannot start or whose output cannot be evaluated
            # also invalidates the merge.
            return name, str(log), str(exc)
        if on_result is not None:
            on_result(run_result)
        if not run_result.ok:
            failed = "failed twice" if run_result.first_failure else "failed"
            return name, str(run_result.log_path), f"{name} {failed} (exit {run_result.exit_code})"
        return None

    if project.prepare:
        log = _log_path(out, "verify.prepare", logs)
        try:
            result = prepare.run(project.prepare, in_place(target), log, abort=abort, on_spawn=on_spawn)
            logs.extend(str(step.log_path) for step in result.steps)
            if not result.ok:
                if result.steps:
                    log = result.steps[-1].log_path
                return "prepare", str(log), f"{result.error}\n{result.tail()}".rstrip()
        except Exception as exc:
            return "prepare", str(log), str(exc)

    checks = sorted(project.checks_for(requested), key=lambda spec: spec.run != "always")
    for group in runner.check_groups(checks):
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
            log = _log_path(out, "verify.tests-lock", logs)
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


def _key(project: Project, target: Path, commit: str) -> str:
    tree = git(["rev-parse", f"{commit}^{{tree}}"], project.repo).strip()
    return verified.key(tree, project.check_list(), prepare.digest(project.prepare, target))


def _checked(project: Project, entry: IntegrationBranch, tip: str) -> bool:
    try:
        return bool(entry.checked and entry.checked["commit"] == tip
                    and entry.checked["key"] == _key(project, Path(entry.worktree), tip))
    except (OSError, WorktreeError):
        return False


@dataclass
class BaselineResult:
    ok: bool
    check: str | None = None
    log: str | None = None
    message: str = ""
    reused_from: dict[str, Any] | None = None
    flaky: bool = False


def _run_checks(checkout: _Checkout, pre: str, commit: str, out: Path, logs: list[str], *,
                record: TaskRecord | None = None, abort: threading.Event | None = None,
                requested: tuple[str, ...] = ()) -> BaselineResult:
    config, project, entry = checkout.config, checkout.project, checkout.entry
    target = checkout.target
    tree = git(["rev-parse", f"{commit}^{{tree}}"], target).strip()
    checks = project.check_list()
    digest = prepare.digest(project.prepare, target)
    cache = (config.server.data_dir, project.name, tree, checks, digest)
    key = verified.key(tree, checks, digest)
    # Checking the attached branch supersedes any earlier tip's verification.
    # A detached candidate can leave the published tip's verification intact.
    if entry.checked and (record is None or entry.checked["commit"] == commit or entry.checked["key"] == key):
        entry.checked = None
        checkout.save()
    verified.invalidate(*cache)
    results: list[runner.CheckResult] = []

    def record_check(result: runner.CheckResult) -> None:
        if not result.ok or result.flaky:
            verified.invalidate(*cache)
        if record:
            record.events.append("check", round=record.round, source="integration", **result.event_fields())
        results.append(result)

    failure = _verify(config, project, target, out, logs, on_result=record_check,
                      on_spawn=checkout.spawned, abort=abort, requested=requested)
    if failure:
        check, log, message = failure
        if not results or results[-1].ok:
            verified.invalidate(*cache)
            if record:
                record.events.append("check", round=record.round, source="integration", name=check,
                                     ok=False, log_path=log, message=message)
        return BaselineResult(False, check, log or None, message)
    if abort and abort.is_set():
        return BaselineResult(False, message="verification interrupted")
    _check_target(config, project, entry.branch, target, pre, detached=commit if record else None)
    if _key(project, target, commit) != key:
        raise IntegrationError(f"{entry.branch}: verification inputs changed during checks")
    entry.checked = dict(commit=commit, key=key, ts=now_iso())
    checkout.save()
    flaky = any(result.flaky for result in results)
    if not flaky and not git(["status", "--porcelain"], target):
        verified.write(*cache, task=record.id if record else entry.milestone,
                       round=record.round if record else 0, source="integration" if record else "baseline")
    return BaselineResult(True, results[-1].name if results else "prepare" if logs else None,
                          logs[-1] if logs else None, flaky=flaky)


def verify_baseline(config: Config, project_name: str, branch: str, out: Path, *,
                    abort: threading.Event) -> BaselineResult:
    project = config.project(project_name)
    with _branch_lock(config, project, branch, abort=abort) as lock:
        if not lock.acquired:
            return BaselineResult(False, message="verification interrupted")
        with _checkout(config, project, branch) as checkout:
            tip = _tip(project, branch)
            prior = _reuse(config, project, checkout.target, tip)
            if prior:
                return BaselineResult(True, reused_from=prior)
            return _run_checks(checkout, tip, tip, out, [], abort=abort)


@contextmanager
def final_check(config: Config, project_name: str, branch: str, out: Path, *,
                abort: threading.Event) -> Iterator[tuple[str, BaselineResult | None]]:
    """Keep the branch lock through the caller's durable completion write."""
    project = config.project(project_name)
    with _branch_lock(config, project, branch, abort=abort) as lock:
        if not lock.acquired:
            yield "", BaselineResult(False, message="verification interrupted")
            return
        result = None
        with _checkout(config, project, branch) as checkout:
            tip = _tip(project, branch)
            if not _checked(project, checkout.entry, tip):
                result = _run_checks(checkout, tip, tip, out, [], abort=abort)
        yield tip, result


def assert_checked(config: Config, project_name: str, branch: str, tip: str) -> None:
    project = config.project(project_name)
    entry = assert_auto_merge_allowed(config, project, branch)
    if entry.busy is not None or not _checked(project, entry, tip) or _tip(project, branch) != tip:
        raise IntegrationError(f"{branch}: integration branch or checks changed before completion")


def _fail(record: TaskRecord, branch: str, reason: str, **details: str) -> None:
    if record.state == State.APPROVED and (record.meta.get("worktree_removed")
                                           or not (Path(record.meta["worktree"]) / ".git").exists()):
        # Without a checkout there is nothing for reopen to recover.
        pass
    elif record.state == State.FAILED:
        # transition saved the state but died before appending its event.
        record.events.append("state", round=record.round, reason=reason,
                             **{"from": State.AWAITING_HUMAN.value, "to": State.FAILED.value})
    else:
        record.transition(State.FAILED, reason=reason)
    record.events.append("error", None, branch=branch, reason=reason, **details)
    (record.dir / "report.md").write_text(ops.task_report(record), encoding="utf-8")


def _finish_merge(config: Config, project: Project, entry: IntegrationBranch, record: TaskRecord) -> None:
    pending = record.meta["integrating"]
    commit, merged, method = pending["commit"], pending["merge_commit"], pending["method"]
    branch = entry.branch
    verification = dict(verified=pending["verified"], reused_from=pending["reused_from"])
    with _registry(config, project, branch) as (path, branches):
        merges = branches[branch].merges
        if not any(m["task"] == record.id and m["merge_commit"] == merged for m in merges):
            merges.append(dict(task=record.id, commit=commit, merge_commit=merged,
                               ts=pending.get("ts") or now_iso(), **verification))
            _save(path, branches)

    # A transition writes meta before its state event. Repair either half once.
    for src, dst in ((State.AWAITING_HUMAN, State.APPROVED), (State.APPROVED, State.MERGED)):
        if dst == State.APPROVED and pending.get("human_approved"):
            continue
        fields = dict(commit=commit, merged=dst == State.MERGED)
        if record.state == src:
            if dst == State.MERGED:
                record.update(merged=True, merge_commit=merged, merged_via=method, merge_dir=entry.worktree,
                              integration_branch=branch, branch_delete_pending=False, branch_deleted=False)
            record.transition(dst, **fields)
        elif record.state == dst and not any(e.get("to") == dst.value and e.get("round") == record.round
                                              for e in record.events.read({"state"})):
            record.events.append("state", round=record.round, **{"from": src.value, "to": dst.value}, **fields)
    if record.state != State.MERGED:
        raise IntegrationError(f"{record.id}: unexpected state {record.state} during publication")
    if not any(e.get("source") == "integration" and e.get("merge_commit") == merged
               for e in record.events.read({"merge"})):
        record.events.append("merge", by=pending["by"], source="integration", base=branch,
                             commit=commit, merge_commit=merged, method=method, **verification)
    ops._merge_cleanup(config, project, record, ops._approval_worktree(project, record),
                       human_approved=pending.get("human_approved", False))
    if "diffstat" in pending:
        ops._approval_note(config, record, pending["diffstat"])
    (record.dir / "report.md").write_text(ops.task_report(record), encoding="utf-8")
    record.update(integrating=None)


def _recover_failure(record: TaskRecord, branch: str) -> None:
    if record.state not in (State.AWAITING_HUMAN, State.APPROVED, State.FAILED):
        return
    for event in reversed(record.events.read({"check", "state", "error"})):
        if event["type"] == "error" and event.get("reason") == "integration_verify_failed":
            return
        if event["type"] == "state":
            return
        if event.get("source") == "integration" and event.get("round") == record.round:
            if event.get("ok") is False:
                _fail(record, branch, "integration_verify_failed", step=event["name"],
                      log=event.get("log_path", ""), message=event.get("message", "Integration check failed"))
            return


def recover(config: Config, store: TaskStore, project_name: str, branch: str) -> None:
    """Reconcile all interrupted publications before run accounting or baseline reuse."""
    project = config.project(project_name)
    with _branch_lock(config, project, branch), ops._changing_queue(config, timeout=None):
        entry = get(config, project, branch)
        if entry is None:
            raise IntegrationError(f"{project_name}/{branch}: unregistered integration branch")
        records = [r for r in store.list() if r.meta["project"] == project_name
                   and (r.meta.get("base_branch") == branch
                        or (r.meta.get("integrating") or {}).get("branch") == branch)]
        # A surviving update-ref may still publish. Settle it before deciding
        # whether to finish or discard a pending publication.
        if entry.busy is not None:
            _stop_children(entry.busy)
        tip = git(["show-ref", "--verify", "--hash", f"refs/heads/{branch}"], project.repo, check=False).strip()
        published = set()
        for record in records:
            pending = record.meta.get("integrating")
            if pending is None:
                continue
            pre, result = pending.get("pre"), pending.get("merge_commit")
            matches = (pending.get("branch") == branch == record.meta.get("base_branch")
                       and pre and result and tip and pending.get("commit") == record.meta.get("commit")
                       and record.state in (State.AWAITING_HUMAN, State.APPROVED, State.MERGED))
            if matches and ops._ancestor(project.repo, result, tip):
                published.add(record.id)
            elif not matches or tip != pre or record.state == State.MERGED:
                raise IntegrationError(f"{record.id}: expected {branch} at pre {pre} or containing result "
                                       f"{result}, current tip {tip or 'missing'}")
        try:
            if entry.busy is not None:
                _Checkout(config, project, entry).restore()
            elif published or entry.state == "active":
                assert_auto_merge_allowed(config, project, branch)
                _Checkout(config, project, entry).restore()
                if published and git(["status", "--porcelain", "--untracked-files=no"], Path(entry.worktree)):
                    raise IntegrationError(f"{project_name}/{branch}: dirty integration worktree {entry.worktree}")
        except (OSError, WorktreeError, LockError) as exc:
            raise IntegrationError(f"{project_name}/{branch}: {exc}") from exc
        for record in records:
            if record.id in published:
                _finish_merge(config, project, entry, record)
            elif record.meta.get("integrating") is not None:
                record.update(integrating=None)
            else:
                _recover_failure(record, branch)


def human_approval(record: TaskRecord) -> dict | None:
    """Only the latest approval can authorize the recorded commit."""
    approval = next((event for event in reversed(record.events.read({"human"}))
                     if event.get("action") == "approve"), None)
    if approval and approval.get("commit") and approval["commit"] == record.meta.get("commit"):
        return approval
    return None


def _prior_commits(record: TaskRecord, wt: Worktree) -> list[ops.Finding]:
    # On a retry exclude only the orchestrator's own commit. An interrupted
    # commit is checked against its saved parent and tree by _commit_reviewed.
    commit = record.meta.get("commit")
    if pending := record.meta.get("committing"):
        prior = pending["parent"]
    elif commit and commit != record.meta.get("worker_commit"):
        prior = git(["show", "-s", "--format=%P", commit], wt.repo).strip()
    else:
        prior = commit or git(["rev-parse", "--verify", f"refs/heads/{wt.branch}"], wt.repo).strip()
    if prior == wt.base_commit:
        return []
    return [ops.Finding(f"history:{wt.base_commit}:{prior}",
                        f"Task branch already had commits beyond the recorded base ({prior})")]


def _path_findings(project: Project, pre: str, merged: str) -> list[ops.Finding]:
    # Raw records include the resulting mode and blob, independent of the
    # detached merge's timestamp. Count both sides of a rename.
    entries = changed_entries(project.repo, pre, merged)
    count = len(entries)
    limit = project.max_changed_files
    findings = []
    for path, info in entries.items():
        reasons = []
        if any(glob_match(path, pattern) for pattern in project.forbidden_paths):
            reasons.append("Forbidden path changed")
        if count > limit:
            reasons.append(f"Changed {count} files (maximum {limit})")
        if reasons:
            text = f"{', '.join(reasons)}: {path}"
            findings.append(ops.Finding(f"path:{info}:{text}", text))
    return findings


def _verify_approved_inputs(project: Project, record: TaskRecord, wt: Worktree) -> None:
    commit = record.meta["commit"]
    # An earlier acceptance can outlive a revert or a change to prepare.inputs.
    try:
        prepare.verify_commit(project.prepare, wt, commit, None, None)
        return
    except WorktreeError:
        accepted = record.meta.get("accepted_prepare")
        if not accepted:
            raise
    blobs = record.meta.get("accepted_prepare_blobs")
    if blobs is None and wt.path.is_dir() and prepare.digest(project.prepare, wt.path) == accepted:
        # Older acceptances recorded only the working-file digest.
        blobs = prepare.normalized_inputs(project.prepare, wt, accepted)
    prepare.verify_commit(project.prepare, wt, commit, blobs, accepted)


def _detected_merge(config: Config, project: Project, record: TaskRecord, wt: Worktree,
                    branch: str, tip: str) -> IntegrationResult:
    record.update(merged=True, merged_via="detected", merge_commit=tip, merge_dir=None)
    record.transition(State.MERGED, merged=True, merged_via="detected")
    record.events.append("merge", by="auto", method="detected", merge_dir=None,
                         commit=tip, base=branch, source="detected")
    ops._merge_cleanup(config, project, record, wt)
    (record.dir / "report.md").write_text(ops.task_report(record), encoding="utf-8")
    return IntegrationResult(record.id, branch, record.meta["commit"], tip, False, True, None, [])


def merge_task(config: Config, store: TaskStore, task_id: str, *, by: str = "autopilot",
               verify: bool = True, reuse: bool = False) -> IntegrationResult:
    record = ops._load(store, task_id)
    project = config.project(record.meta["project"])
    onboarding.require_approved(config, project)
    branch = record.meta.get("base_branch")
    if not branch:
        raise IntegrationError(f"{project.name}/{branch}: {task_id} has no recorded base_branch")
    label = f"{project.name}/{branch}: {task_id}"
    with _branch_lock(config, project, branch), ops._changing_queue(config):
        record = ops._load(store, task_id)
        approved = record.state == State.APPROVED
        if (record.state not in (State.AWAITING_HUMAN, State.APPROVED) or record.meta.get("base_branch") != branch
                or record.meta["project"] != project.name):
            raise IntegrationError(f"{label}: expected awaiting_human or approved on the recorded base branch")
        permits: set[str] = set()
        if approved:
            approval = human_approval(record)
            if not approval:
                raise IntegrationError(f"{label}: missing human approval for the recorded commit")
            permits.update(approval.get("permits", []))
        else:
            reviews = record.events.read({"review"})
            if not reviews or reviews[-1].get("verdict") != "pass":
                raise IntegrationError(f"{label}: latest review must pass")
        logs: list[str] = []
        with _checkout(config, project, branch) as checkout:
            target = checkout.target
            pre = _tip(project, branch)
            wt = ops._approval_worktree(project, record)
            if wt.branch == branch or wt.path.resolve() in (target.resolve(), project.repo.resolve()):
                raise IntegrationError(f"{label}: expected a separate task worktree and branch")
            message = f"{task_id}: {record.meta['title']}"
            if approved and ops._ancestor(wt.repo, record.meta["commit"], pre):
                return _detected_merge(config, project, record, wt, branch, pre)
            findings = ops.audit_findings(record)
            unchecked = bool(findings)
            findings.extend(_prior_commits(record, wt))

            def blocked(sha: str, candidate: str | None = None) -> IntegrationResult:
                outstanding = [item for item in findings if item.key not in permits]
                reason = ("dependency_merge" if all(item.key.startswith("dependency:") for item in outstanding)
                          else "audit_violation")
                record.events.append("error", round=record.round, reason=reason, branch=branch, candidate=candidate,
                                     message=" / ".join(item.text for item in outstanding),
                                     findings=[asdict(item) for item in findings])
                return IntegrationResult(task_id, branch, sha, candidate, False, False, reason, logs)

            note = {}
            if approved:
                commit = record.meta["commit"]
                if project.prepare:
                    try:
                        _verify_approved_inputs(project, record, wt)
                    except (OSError, WorktreeError) as exc:
                        findings.append(ops.Finding(f"dependency:commit:{commit}", str(exc)))
            else:
                # A blocked task input normally transitions to dependency_change.
                # Keep an outstanding audit decision in front of that transition.
                if (findings and project.prepare and (wt.path / ".git").exists()
                        and prepare.inspect_task(project.prepare, wt).blocked(record.meta.get("accepted_prepare"))):
                    return blocked(_tip(project, wt.branch))
                note["diffstat"] = ops._diffstat(record, project, wt, wt.branch)
                commit = ops._commit_reviewed(project, record, wt, message, record.dir / "approved.patch",
                                              export_commit_patch, [], integrating=True)
                record.update(merged=False)
                # A branch update racing the initial inspection must not slip
                # an extra parent into the actual commit.
                for item in _prior_commits(record, wt):
                    if item not in findings:
                        findings.append(item)
            method = project.merge_method
            _check_target(config, project, branch, target, pre)
            try:
                merged = merge_detached(target, pre, commit, method=method, message=message,
                                        on_spawn=checkout.spawned)
            except WorktreeError as exc:
                if any(item.key not in permits for item in findings):
                    return blocked(commit)
                reason = "integration_conflict"
                _fail(record, branch, reason, message=str(exc))
                return IntegrationResult(task_id, branch, commit, None, False, False, reason, logs)

            findings.extend(_path_findings(project, pre, merged))
            findings.extend(ops.Finding(key, text) for key, text in
                            prepare.merge_mixtures(project.prepare, wt, pre, commit, merged))
            if any(item.key not in permits for item in findings):
                return blocked(commit, merged)

            reused_from = _reuse(config, project, target, merged, record) if verify and reuse and not unchecked else None
            if verify and reused_from is None:
                requested = tuple(pipeline._acceptance_checks(record.spec())) if unchecked else ()
                result = _run_checks(checkout, pre, merged, record.dir / "integration", logs,
                                     record=record, requested=requested)
                if not result.ok:
                    reason = "integration_verify_failed"
                    _fail(record, branch, reason, step=result.check or "", log=result.log or "", message=result.message)
                    return IntegrationResult(task_id, branch, commit, merged, False, False, reason, logs)

            _check_target(config, project, branch, target, pre, detached=merged)
            record.update(integrating=dict(branch=branch, pre=pre, commit=commit, merge_commit=merged,
                                           method=method, verified=verify, reused_from=reused_from,
                                           by=by, ts=now_iso(), human_approved=approved, **note))
            # Keep the ref comparison in Git. HEAD is checkout-local and must
            # still be detached at the exact object that passed verification.
            if (git(["branch", "--show-current"], target).strip()
                    or git(["rev-parse", "HEAD"], target).strip() != merged):
                raise IntegrationError(f"{label}: checkout changed before publication")
            git(["update-ref", f"refs/heads/{branch}", merged, pre], target, on_spawn=checkout.spawned)
        _finish_merge(config, project, checkout.entry, record)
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


def merged_commit(project: Project, record: TaskRecord) -> str | None:
    meta = record.meta
    task = meta.get("commit")
    result = meta.get("merge_commit")
    if meta.get("manual") or meta.get("merged_via") in {"manual", "detected"}:
        return task
    if meta.get("merge_skipped"):
        # A retry keeps the original squash commit. An ancestry-based skip
        # records a possibly later base tip, even when squash was requested.
        if meta.get("merged_via") == "squash" and result and not (task and ops._ancestor(project.repo, task, result)):
            return result
        return task
    return result or task


def contained(project: Project, record: TaskRecord, ref: str, merge: dict | None = None) -> bool:
    if record.state != State.MERGED or record.meta["project"] != project.name:
        return False
    if record.meta.get("repo") and Path(record.meta["repo"]).resolve() != project.repo.resolve():
        return False
    commit = merged_commit(project, record)
    if merge:
        if commit and commit != merge["merge_commit"]:
            return False
        commit = merge["merge_commit"]
    return bool(commit and ops._ancestor(project.repo, commit, ref))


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
        ref = git(["show-ref", "--verify", "--hash", f"refs/heads/{branch}"], repo, check=False).strip()
        if not ref:
            raise UnknownIntegration(f"{project}/{branch}: missing integration branch")
        base_ref = f"refs/heads/{base}"
    blocking = []
    if entry.busy is not None:
        blocking.append(f"Integration checkout {branch} is busy, resume the run first")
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

    tip = git(["rev-parse", "--verify", ref], repo).strip() if entry.accepted else ref
    plan = load_plan(settings.plan_path)
    if plan.project != project:
        raise IntegrationError(f"{settings.plan_path}: expected project {project}")
    items = plan_items(plan, entry.milestone, store)
    planned = {item["id"] for item in items}
    registered = {merge["task"]: merge for merge in entry.merges}
    records = {r.id: r for r in store.list() if r.meta["project"] == project}
    tasks = []
    finished = set()
    for task_id in dict.fromkeys([*registered, *records]):
        record = records.get(task_id)
        if not record:
            continue
        meta = record.meta
        merge = registered.get(task_id)
        pending = meta.get("integrating")
        if pending is not None and (merge or task_id in planned or meta.get("base_branch") == branch
                                    or pending.get("branch") == branch):
            blocking.append(f"Task {task_id} is integrating, resume the run first")
        if not merge and task_id not in planned and meta.get("base_branch") != branch:
            continue
        if not contained(settings, record, tip, merge):
            continue
        finished.add(task_id)
        if not merge:
            commit = merged_commit(settings, record)
            if meta.get("base_branch") != branch or not commit or ops._ancestor(repo, commit, entry.base_commit):
                continue
        history_events = record.events.read({"merge"})
        event: dict = next((e for e in reversed(history_events) if e.get("source") != "acceptance"), {})
        method = meta.get("merged_via") or event.get("method")
        by = event.get("by") if method != "detected" else None
        source = merge or meta
        notes = record.dir / "planner_notes.md"
        reviews = record.events.read({"review"})
        tasks.append(dict(task=record.id, title=record.meta["title"], commit=source.get("commit"),
                          merge_commit=source.get("merge_commit") or source.get("commit"),
                          verified=merge["verified"] if merge else False, method=method, by=by,
                          reused_from=merge["reused_from"] if merge else None,
                          review_rounds=record.meta.get("review_rounds", 0),
                          last_review_verdict=reviews[-1].get("verdict") if reviews else None,
                          notes_path=str(notes) if notes.is_file() else None,
                          tokens_billable=record.meta.get("tokens_billable", 0)))
    incomplete = [item["id"] for item in items if item["id"] not in finished]
    warnings: list[str] = []
    if not _checked(settings, entry, tip):
        warnings.append(f"Warning: the current tip of {branch} has not been verified here with the current checks.")
    issue_warnings: list[str] = []
    issues = open_issues.for_milestone(records, plan, entry.milestone, warnings=issue_warnings)
    if issue_warnings:
        warnings.append("Warning: the open issue list may be incomplete.")
        warnings.extend(issue_warnings)
    return dict(project=project, milestone=entry.milestone, branch=branch, base_branch=base,
                state=entry.state, accepted=entry.accepted, run=run, commits=commits[:200],
                truncated=len(commits) > 200, diffstat=diffstat, files_changed=files, tasks=tasks,
                plan_items=items, ready=not blocking and not incomplete, blocking=blocking, incomplete=incomplete,
                warning="\n".join(warnings) or None, **open_issues.preview(issues))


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
            raise WorktreeError(f"{branch}: tip differs from recorded task commit {squash_tip}")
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
            if not contained(project, record, f"{commit}^2", merge):
                raise WorktreeError(f"{branch}: recorded merge is not in the accepted integration branch")
            squash_tip = None
            if meta.get("merged_via") in {"squash", "rebase"}:
                source = merge or meta
                squash_tip = source.get("commit")
                # contained() already checked the effective merge against the
                # accepted second parent. A skipped merge can record a later tip.
                if not squash_tip or not source.get("merge_commit"):
                    raise WorktreeError(f"{branch}: cannot verify rewritten commit in the accepted merge")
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


def check_acceptance(view: dict[str, Any], *, partial: bool = False) -> None:
    reasons = list(view["blocking"])
    if view["incomplete"] and not partial:
        reasons.append("Incomplete milestone tasks: " + ", ".join(view["incomplete"]))
    if reasons:
        raise IntegrationError("; ".join(reasons))


def accept(config: Config, store: TaskStore, project: str, branch: str, *, by: str,
           partial: bool = False) -> dict[str, Any]:
    from orch import autopilot

    settings = config.project(project)
    with _branch_lock(config, settings, branch), ops._changing_queue(config):
        view = acceptance(config, store, project, branch)
        check_acceptance(view, partial=partial)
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
