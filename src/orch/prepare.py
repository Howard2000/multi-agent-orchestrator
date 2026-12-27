"""Worktree-local dependency installation and task input approval."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
import hashlib
import json
from pathlib import Path, PureWindowsPath
import threading

from orch import runner
from orch.config import CheckSpec, PrepareSpec
from orch.worktree import Snapshot, Worktree, WorktreeError, _git_bytes, git, snapshot


def _names(entries: list[PrepareSpec]) -> list[str]:
    return list(dict.fromkeys(PureWindowsPath(name).as_posix() for entry in entries for name in entry.inputs))


def _inputs(entries: list[PrepareSpec], root: Path) -> dict[str, str | None]:
    hashes: dict[str, str | None] = {}
    root = root.resolve()
    for name in _names(entries):
        path = root / name
        # Do not follow a worker-created link to an arbitrary host file.
        if path.resolve() != path:
            raise WorktreeError(f"prepare.inputs: unexpected link at {name}")
        try:
            hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        except FileNotFoundError:
            hashes[name] = None
    return hashes


def _digest(entries: list[PrepareSpec], hashes: dict[str, str | None]) -> str:
    payload = json.dumps([[asdict(entry) for entry in entries], hashes], sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def digest(entries: list[PrepareSpec], root: Path) -> str:
    return _digest(entries, _inputs(entries, root))


def _tree_blobs(wt: Worktree, ref: str, names: list[str]) -> dict[str, str | None]:
    if not names:
        return {}
    tree = git(["--literal-pathspecs", "ls-tree", "-z", ref, "--", *names], wt.repo)
    hashes: dict[str, str | None] = dict.fromkeys(names)
    for entry in tree.split("\0"):
        if not entry:
            continue
        info, name = entry.split("\t", 1)
        mode, kind, oid = info.split()
        if kind != "blob" or mode == "120000":
            raise WorktreeError(f"prepare.inputs: expected a regular file at {name}")
        hashes[name] = oid
    return hashes


@dataclass
class Decision:
    digest: str
    changed_inputs: list[str]

    def blocked(self, accepted: str | None) -> bool:
        return bool(self.changed_inputs) and self.digest != accepted


def inspect_task(entries: list[PrepareSpec], wt: Worktree) -> Decision:
    hashes = _inputs(entries, wt.path)
    changed = []
    for name, oid in _tree_blobs(wt, wt.base_commit, list(hashes)).items():
        # Reproduce the base checkout, regardless of which branch the main
        # checkout is on or what the worker has written to .gitattributes.
        base = None
        if oid is not None:
            content = _git_bytes([f"--attr-source={wt.base_commit}", "cat-file", "--filters",
                                  f"--path={name}", oid], wt.repo, {0})
            base = hashlib.sha256(content).hexdigest()
        if hashes[name] != base:
            changed.append(name)
    return Decision(_digest(entries, hashes), changed)


def normalized_inputs(entries: list[PrepareSpec], wt: Worktree, accepted: str) -> dict[str, str | None]:
    """Capture the Git blobs for accepted bytes before a commit can change the checkout."""
    hashes = _inputs(entries, wt.path)
    if _digest(entries, hashes) != accepted:
        raise WorktreeError("prepare inputs changed since acceptance")
    blobs = {name: git(["hash-object", "--", name], wt.path).strip() if value is not None else None
             for name, value in hashes.items()}
    if digest(entries, wt.path) != accepted:
        raise WorktreeError("prepare inputs changed during normalization")
    return blobs


def verify_commit(entries: list[PrepareSpec], wt: Worktree, commit: str,
                  accepted_blobs: dict[str, str | None] | None, accepted: str | None) -> None:
    # Compare whole sets: accepting two changes together does not authorize
    # publishing just one. Git may have normalized LF/CRLF during staging.
    names = _names(entries)
    actual = _tree_blobs(wt, commit, names)
    expected = accepted_blobs if accepted_blobs is not None else _tree_blobs(wt, wt.base_commit, names)
    if actual == expected:
        return
    changed = sorted(name for name in actual.keys() | expected.keys()
                     if name not in actual or name not in expected or actual[name] != expected[name])
    if accepted_blobs is not None and accepted and wt.path.is_dir() and actual.keys() == expected.keys():
        # With autocrlf, add can preserve CRLF already present in the index even
        # when hash-object predicts LF. For mismatches require the exact accepted
        # bytes. Keep working bytes for paths whose normalized blobs matched.
        hashes = _inputs(entries, wt.path)
        for name in changed:
            oid = actual[name]
            hashes[name] = (hashlib.sha256(_git_bytes(["cat-file", "blob", oid], wt.repo, {0})).hexdigest()
                            if oid is not None else None)
        if _digest(entries, hashes) == accepted:
            return
    raise WorktreeError(f"{commit}: unaccepted dependency inputs in commit: " + ", ".join(changed))


def merge_mixtures(entries: list[PrepareSpec], wt: Worktree, pre: str, commit: str,
                   result: str) -> list[tuple[str, str]]:
    """Compare each installer's entire input set against both accepted trees."""
    names = _names(entries)
    before, task, merged = (_tree_blobs(wt, ref, names) for ref in (pre, commit, result))
    mixtures = []
    for index, entry in enumerate(entries, 1):
        paths = _names([entry])
        inputs = {path: merged[path] for path in paths}
        if any(all(tree[path] == oid for path, oid in inputs.items()) for tree in (before, task)):
            continue
        digest = _digest([entry], inputs)
        mixtures.append((f"dependency:{index}:{digest}",
                         f"Unreviewed prepare #{index} input mixture ({', '.join(paths)}) [{digest}]"))
    return mixtures


def stamp_path(root: Path) -> Path:
    return root / git(["rev-parse", "--git-path", "orch-prepared.json"], root).strip()


_INTERRUPTION_FILE = "orch-preparing.json"


def interruption_path(root: Path) -> Path:
    return stamp_path(root).with_name(_INTERRUPTION_FILE)


def _changed(before: Snapshot, after: Snapshot) -> list[str]:
    missing = object()
    return sorted(name for name in before.files.keys() | after.files.keys()
                  if before.files.get(name, missing) != after.files.get(name, missing))


@dataclass
class Interruption:
    head: str
    paths: list[str]
    head_moved: bool


def interrupted(wt: Worktree, path: Path) -> Interruption | None:
    """Compare with the installer's original base, even after a detached HEAD moved."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        before = Snapshot(data["head"], data["files"])
        base = data.get("base_commit", wt.base_commit)
        if not isinstance(before.head, str) or not isinstance(before.files, dict) or not isinstance(base, str):
            raise ValueError
    except FileNotFoundError:
        return None
    except (KeyError, TypeError, ValueError) as exc:
        raise WorktreeError(f"{path}: invalid prepare snapshot") from exc
    after = snapshot(replace(wt, base_commit=base))
    if before == after:
        path.unlink()
        return None
    return Interruption(before.head, _changed(before, after), before.head != after.head)


def _prepared(stamp: Path, expected: str) -> bool:
    try:
        data = json.loads(stamp.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, ValueError):
        return False
    return isinstance(data, dict) and data.get("digest") == expected


def _remember_changes(marker: Path, current: Snapshot, paths: list[str]) -> None:
    # Only paths still in the diff can taint a retry. None represents a tracked deletion.
    leftovers = {name: current.files[name] for name in paths if name in current.files}
    if leftovers:
        marker.write_text(json.dumps(leftovers, sort_keys=True) + "\n", encoding="utf-8")
    else:
        marker.unlink(missing_ok=True)


def _remaining_changes(marker: Path, current: Snapshot) -> list[str]:
    try:
        previous = json.loads(marker.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        raise WorktreeError(f"{marker}: invalid prepare failure record") from exc
    if not isinstance(previous, dict):
        raise WorktreeError(f"{marker}: invalid prepare failure record")
    remaining = [name for name, value in previous.items()
                 if name in current.files and current.files[name] == value]
    if len(remaining) != len(previous) or not remaining:
        _remember_changes(marker, current, remaining)
    return remaining


@dataclass
class Result:
    steps: list[runner.CheckResult] = field(default_factory=list)
    changed_inputs: list[str] = field(default_factory=list)
    blocked: Decision | None = None
    error: str = ""
    interrupted: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.blocked is None and not self.error

    def tail(self) -> str:
        if not self.steps:
            return ""
        path = self.steps[-1].log_path
        try:
            return "\n".join(runner.log_tail(log) for log in (path, path.with_name(path.name + ".stderr"))
                             if log.is_file()).strip()
        except runner.RunnerError as exc:
            return str(exc)


def run(entries: list[PrepareSpec], wt: Worktree, log: Path, *, task: bool = False,
        accepted: str | None = None, abort: threading.Event | None = None,
        on_spawn: Callable[[int], None] | None = None,
        stop: Callable[[], bool] | None = None) -> Result:
    """Prepare once per digest. Task callers must also satisfy the permission gate."""
    result = Result()
    active: Path | None = None
    try:
        stamp = stamp_path(wt.path)
        pending = stamp.with_name(_INTERRUPTION_FILE)
        interruption = interrupted(wt, pending)
        if interruption:
            result.interrupted = interruption.paths + (["HEAD"] if interruption.head_moved else [])
            result.error = "Interrupted preparation changed " + ", ".join(result.interrupted)
            return result
        if not entries:
            return result
        marker = stamp.with_name("orch-prepare-failed.json")
        if marker.exists():
            remaining = _remaining_changes(marker, snapshot(wt))
            if remaining:
                result.error = "prepare changed " + ", ".join(remaining)
                return result
        if task:
            decision = inspect_task(entries, wt)
            result.changed_inputs = decision.changed_inputs
            if decision.blocked(accepted):
                result.blocked = decision
                return result
            expected = decision.digest
        else:
            expected = digest(entries, wt.path)
        if _prepared(stamp, expected):
            return result
        stamp.unlink(missing_ok=True)
        before = snapshot(wt)
        temporary = pending.with_suffix(".tmp")
        temporary.write_text(json.dumps(dict(base_commit=wt.base_commit, **asdict(before))), encoding="utf-8")
        temporary.replace(pending)
        active = pending
        for index, entry in enumerate(entries, 1):
            if (abort and abort.is_set()) or (stop and stop()):
                result.error = "prepare interrupted"
                break
            if digest(entries, wt.path) != expected:
                result.error = "prepare inputs changed during installation"
                break
            path = log if index == 1 else log.with_name(f"{log.stem}.{index}.log")
            spec = CheckSpec("prepare", entry.cmd, entry.cwd, entry.timeout_sec)
            step = runner.run_check(spec, wt.path, path, abort=abort, on_spawn=on_spawn)
            result.steps.append(step)
            if step.aborted and abort is not None:
                abort.set()
            after = snapshot(wt)
            changed = _changed(before, after)
            if changed or before.head != after.head:
                _remember_changes(marker, after, changed)
                result.error = "prepare changed " + ", ".join(changed or ["HEAD"])
            elif not step.ok:
                result.error = f"prepare failed (exit {step.exit_code}, timed_out={step.timed_out})"
            elif digest(entries, wt.path) != expected:
                result.error = "prepare inputs changed during installation"
            if result.error:
                break
        else:
            stamp.write_text(json.dumps({"digest": expected}) + "\n", encoding="utf-8")
    except (OSError, WorktreeError, runner.RunnerError) as exc:
        result.error = str(exc)
    # Deliberately outside a finally: an interrupted command has no known outcome.
    if active is not None:
        try:
            active.unlink()
        except OSError as exc:
            result.error = str(exc)
    return result
