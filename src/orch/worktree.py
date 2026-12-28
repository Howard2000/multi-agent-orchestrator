"""Git worktree lifecycle, cumulative change auditing, and patch export."""

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Protocol

from orch import programs


ORCH_TMP = ".orch-tmp"
class SandboxDelete(Protocol):
    def __call__(self, target: Path, cwd: Path) -> bool: ...


class WorktreeError(Exception):
    """A worktree operation failed; Git failures include command and stderr."""


def _git_bytes(args: list[str], cwd: Path, allowed: set[int] | None, *, index: Path | None = None,
               on_spawn: Callable[[int], None] | None = None) -> bytes:
    command = ["git.exe" if os.name == "nt" else "git", "-c", "core.quotepath=false", *args]
    env = None if index is None else {**os.environ, "GIT_INDEX_FILE": str(index)}
    try:
        argv = [programs.require(command[0], env), *command[1:]]
        if on_spawn is None:
            result = subprocess.run(argv, cwd=cwd, capture_output=True, env=env)
        else:
            with subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env) as child:
                try:
                    on_spawn(child.pid)
                except BaseException:
                    child.kill()
                    child.communicate()
                    raise
                stdout, errors = child.communicate()
                result = subprocess.CompletedProcess(command, child.returncode, stdout, errors)
    except OSError as exc:
        raise WorktreeError(f"{cwd}: {command!r}: {exc}") from exc
    if allowed is not None and result.returncode not in allowed:
        stderr = result.stderr.decode("utf-8", errors="replace")
        raise WorktreeError(
            f"{cwd}: {command!r} exited {result.returncode}; stderr: {stderr}"
        )
    return result.stdout


def _git(args: list[str], cwd: Path, allowed: set[int] | None,
         on_spawn: Callable[[int], None] | None = None) -> str:
    # Paths/refs from git are UTF-8 (core.quotepath=false); file *contents* may not be.
    try:
        return _git_bytes(args, cwd, allowed, on_spawn=on_spawn).decode("utf-8")
    except UnicodeError as exc:
        raise WorktreeError(f"{cwd}: git {args!r}: {exc}") from exc


def git(args: list[str], cwd: Path, *, check: bool = True,
        on_spawn: Callable[[int], None] | None = None) -> str:
    return _git(args, cwd, {0} if check else None, on_spawn)


def verify_branch_name(repo: Path, branch: str, field: str) -> None:
    if not isinstance(branch, str) or not branch or "\0" in branch:
        raise WorktreeError(f"Invalid {field}: {branch!r}")
    # --branch also accepts shorthand such as @{-1}; only accept literal names.
    if git(["check-ref-format", "--branch", branch], repo, check=False).rstrip("\n") != branch:
        raise WorktreeError(f"Invalid {field}: {branch!r}")


def verify_base_branch(repo: Path, branch: str) -> None:
    verify_branch_name(repo, branch, "base_branch")
    try:
        git(["rev-parse", "--verify", "--end-of-options", f"refs/heads/{branch}^{{commit}}"], repo)
    except WorktreeError as exc:
        raise WorktreeError(f"{repo}: base_branch {branch!r} does not resolve to a local branch") from exc


@dataclass
class Worktree:
    repo: Path
    path: Path
    branch: str
    base_commit: str
    isolated: bool


def create_worktree(
    repo: Path, worktree_root: Path, task_id: str, base_ref: str, branch: str | None = None
) -> Worktree:
    repo = repo.resolve()
    root = worktree_root.resolve()
    path = root / task_id
    if not task_id or path.resolve().parent != root or "/" in task_id or "\\" in task_id:
        raise WorktreeError(f"Invalid task_id: {task_id!r}")
    base_commit = git(["rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}"], repo).strip()
    branch = branch or f"orch/{task_id}"
    if path.exists() or path.is_symlink():
        raise WorktreeError(f"Worktree path already exists: {path}")
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise WorktreeError(f"{root}: {exc}") from exc
    # Git rejects an existing branch, including one checked out elsewhere.
    git(["worktree", "add", "-b", branch, str(path), base_commit], repo)
    return Worktree(repo, path, branch, base_commit, True)


def open_worktree(repo: Path, path: Path, branch: str, base_commit: str) -> Worktree:
    repo, path = repo.resolve(), path.resolve()
    top = Path(git(["rev-parse", "--show-toplevel"], path).strip()).resolve()
    common_args = ["rev-parse", "--path-format=absolute", "--git-common-dir"]
    if top != path or Path(git(common_args, path).strip()).resolve() != Path(
        git(common_args, repo).strip()
    ).resolve():
        raise WorktreeError(f"{path}: not a worktree of {repo}")
    git(["rev-parse", "--verify", f"{base_commit}^{{commit}}"], path)
    return Worktree(repo, path, branch, base_commit, True)


def in_place(repo: Path) -> Worktree:
    repo = repo.resolve()
    return Worktree(repo, repo, git(["branch", "--show-current"], repo).strip(),
                    git(["rev-parse", "HEAD"], repo).strip(), False)


def remove_worktree(wt: Worktree, *, sandbox_delete: SandboxDelete | None = None) -> None:
    if not wt.isolated:
        return
    target, repo = wt.path.resolve(), wt.repo.resolve()
    if target == repo or target in repo.parents:
        raise WorktreeError(f"{wt.path}: refusing to remove the main repository")

    first_error: Exception | None = None

    def remove() -> bool:
        nonlocal first_error
        try:
            git(["worktree", "remove", "--force", str(wt.path)], wt.repo)
        except WorktreeError as exc:
            first_error = first_error or exc
        try:
            # Git may have unregistered a partially removed worktree already.
            if wt.path.exists():
                shutil.rmtree(wt.path)
        except OSError as exc:
            # rmtree's filename identifies the first entry we cannot remove.
            if not isinstance(first_error, OSError):
                first_error = exc
            return False
        return not wt.path.exists()

    if remove():
        git(["worktree", "prune"], wt.repo)
        return
    if sandbox_delete is not None:
        temporary = wt.path / ORCH_TMP
        if temporary.exists():
            sandbox_delete(temporary, cwd=wt.path)
        if remove():
            git(["worktree", "prune"], wt.repo)
            return
        sandbox_delete(wt.path, cwd=wt.path.parent)
        git(["worktree", "prune"], wt.repo)
        if not wt.path.exists():
            return
    entry = first_error.filename if isinstance(first_error, OSError) else wt.path
    raise WorktreeError(
        f"{wt.path}: could not remove worktree; first undeletable entry: {entry}; {first_error}"
    )


@dataclass
class Snapshot:
    head: str
    files: dict[str, str | None]


def _untracked(wt: Worktree) -> list[str]:
    return [p for p in git(["ls-files", "--others", "--exclude-standard",
                           f"--exclude={ORCH_TMP}/", "-z"],
                           wt.path).split("\0") if p]


def snapshot(wt: Worktree) -> Snapshot:
    head = git(["rev-parse", "HEAD"], wt.path).strip()
    # Disable rename detection so both the removed and added path are audited.
    # Let Git check content when stat data differs, without optional index writes.
    entries = git(["--no-optional-locks", "diff", "--name-status", "-z", "--no-renames",
                   wt.base_commit, "--"], wt.path).split("\0")
    paths = set(entries[1::2]) | set(_untracked(wt))
    files: dict[str, str | None] = {}
    for name in sorted(paths):
        if name.casefold().startswith(ORCH_TMP + "/"):
            continue
        path = wt.path / name
        try:
            content = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
            files[name] = hashlib.sha256(content).hexdigest()
        except FileNotFoundError:
            files[name] = None
        except OSError as exc:
            raise WorktreeError(f"{path}: {exc}") from exc
    return Snapshot(head, files)


def changed_files(wt: Worktree) -> list[str]:
    return sorted(snapshot(wt).files)


def changed_entries(repo: Path, before: str, after: str) -> dict[str, str]:
    """Map each changed path to its Git modes, blob IDs and change status."""
    raw = git(["diff", "--raw", "--no-abbrev", "--no-renames", "-z", before, after, "--"], repo)
    fields = raw.split("\0")[:-1]
    return dict(zip(fields[1::2], fields[::2], strict=True))


def _stage_changes(wt: Worktree, exclude: set[str], exclude_globs: list[str],
                   *, index: Path | None = None) -> None:
    paths = [p for p in changed_files(wt)
             if p not in exclude and not p.casefold().startswith(ORCH_TMP + "/")
             and not any(glob_match(p, pattern) for pattern in exclude_globs)]
    # Select paths before rebuilding the index, including staged additions.
    if index is None:
        git(["reset", "--mixed", "HEAD", "--"], wt.path)
    else:
        _git_bytes(["read-tree", "HEAD"], wt.path, {0}, index=index)
    for start in range(0, len(paths), 100):
        _git_bytes(["--literal-pathspecs", "add", "-A", "--", *paths[start:start + 100]],
                   wt.path, {0}, index=index)


def commit_tree(wt: Worktree, *, exclude: set[str], exclude_globs: list[str]) -> str:
    """Compute the tree commit_all would create without touching the real index."""
    with TemporaryDirectory() as directory:
        index = Path(directory) / "index"
        _stage_changes(wt, exclude, exclude_globs, index=index)
        return _git_bytes(["write-tree"], wt.path, {0}, index=index).decode("ascii").strip()


def commit_all(wt: Worktree, message: str, *, exclude: set[str],
               exclude_globs: list[str], author: str | None = None) -> str:
    _stage_changes(wt, exclude, exclude_globs)
    if not git(["diff", "--cached", "--name-only", "-z"], wt.path):
        raise WorktreeError("nothing to commit")
    args = ["commit", "-m", message]
    if author is not None:
        args.extend(["--author", author])
    git(args, wt.path)
    return git(["rev-parse", "HEAD"], wt.path).strip()


def undo_approval(wt: Worktree, commit: str, base_branch: str | None) -> str | None:
    """Restore the approval's parent without touching working files or unrelated history."""
    branch = git(["branch", "--show-current"], wt.path).strip()
    if not branch or branch != wt.branch:
        return None
    parent = git(["rev-parse", "--verify", "--end-of-options", f"{commit}^1"], wt.path).strip()
    # Accept a rebased parent only from the base branch, or a worker commit could escape audit.
    if parent != wt.base_commit:
        if not base_branch:
            return None
        base_ref = f"refs/heads/{base_branch}"
        refs = git(["for-each-ref", "--format=%(refname)", f"--contains={parent}", base_ref], wt.path)
        if base_ref not in refs.splitlines():
            return None
    head = git(["rev-parse", "HEAD"], wt.path).strip()
    if head == parent:
        return parent  # A previous reopen stopped after resetting the branch.
    if head != commit:
        return None
    git(["reset", "--mixed", parent], wt.path)
    return parent


def branch_checkout(repo: Path, branch: str) -> Path | None:
    """The worktree that has `branch` checked out, if any (the main worktree included).

    Git refuses to check one branch out in two worktrees, so a base branch that lives in
    another worktree can only be merged into there.
    """
    entry: dict[str, str] = {}
    entries = []
    for line in git(["worktree", "list", "--porcelain"], repo).splitlines() + [""]:
        if not line:
            if entry:
                entries.append(entry)
            entry = {}
            continue
        key, _, value = line.partition(" ")
        entry[key] = value
    for item in entries:
        if item.get("branch") == f"refs/heads/{branch}":
            path = Path(item["worktree"])
            if "prunable" in item or not path.is_dir():
                raise WorktreeError(
                    f"base branch {branch!r} is checked out in a missing worktree {path}; "
                    f"run: {subprocess.list2cmdline(['git', '-C', str(repo), 'worktree', 'prune'])}")
            return path
    return None


def merge_dir(repo: Path, base_branch: str) -> Path:
    """Where a merge into `base_branch` must run: its checkout, else the main repo."""
    return branch_checkout(repo, base_branch) or repo


def check_merge_target(repo: Path, base_branch: str) -> Path:
    """Verify the directory a merge into `base_branch` would use; return that directory."""
    target = merge_dir(repo, base_branch)
    current = git(["branch", "--show-current"], target).strip()
    if current != base_branch:
        # Only reachable when no worktree has the base checked out, so switching is possible.
        command = subprocess.list2cmdline(["git", "-C", str(target), "switch", base_branch])
        raise WorktreeError(f"{target}: current branch {current!r}; expected base branch "
                            f"{base_branch!r}; run: {command}")
    if git(["status", "--porcelain=v1", "--untracked-files=no"], target):
        raise WorktreeError(f"{target}: dirty tracked files on {base_branch}; cannot merge")
    return target


def rebase_task(wt: Worktree, base_branch: str) -> str:
    if not (wt.path / ".git").exists():
        raise WorktreeError(f"{wt.path}: task worktree is missing; cannot rebase {wt.branch}")
    if git(["branch", "--show-current"], wt.path).strip() != wt.branch:
        raise WorktreeError(f"{wt.path}: expected task branch {wt.branch!r} for rebase")
    try:
        git(["rebase", "--no-update-refs", f"refs/heads/{base_branch}"], wt.path)
    except WorktreeError as exc:
        conflicts = git(["diff", "--name-only", "--diff-filter=U", "-z"], wt.path).strip("\0")
        git(["rebase", "--abort"], wt.path, check=False)
        if conflicts:
            paths = ", ".join(conflicts.split("\0"))
            raise WorktreeError(f"rebase onto {base_branch} conflicted in: {paths}") from exc
        raise
    return git(["rev-parse", "HEAD"], wt.path).strip()


def merge_into_base(repo: Path, branch: str, base_branch: str, *,
                    method: str = "merge-commit", message: str | None = None) -> str:
    # All refs are shared between worktrees; only the checkout we merge in differs.
    repo = check_merge_target(repo, base_branch)
    return _merge_ref(repo, f"refs/heads/{branch}", method, message)


def merge_detached(target: Path, pre: str, commit: str, *, method: str, message: str,
                   on_spawn: Callable[[int], None] | None = None) -> str:
    """Build an integration result without advancing either branch."""
    git(["switch", "--detach", commit if method == "rebase" else pre], target, on_spawn=on_spawn)
    if method == "rebase":
        git(["rebase", "--no-update-refs", pre], target, on_spawn=on_spawn)
        return git(["rev-parse", "HEAD"], target).strip()
    return _merge_ref(target, commit, method, message, detached=True, on_spawn=on_spawn)


def _merge_ref(repo: Path, ref: str, method: str, message: str | None, *, detached: bool = False,
               on_spawn: Callable[[int], None] | None = None) -> str:
    if method == "ff-only":
        try:
            git(["merge-base", "--is-ancestor", "HEAD", ref], repo)
        except WorktreeError as exc:
            raise WorktreeError("base branch has new commits; use merge-commit or rebase") from exc
        args = ["merge", "--ff-only", ref]
    elif method == "squash":
        if message is None:
            raise WorktreeError("squash requires a commit message")
        args = ["merge", "--squash", ref]
    elif method == "merge-commit":
        args = ["merge", "--no-ff", "--no-edit"]
        if message is not None:
            args.extend(["-m", message])
        args.append(ref)
    else:
        raise WorktreeError(f"Unknown merge method {method!r}")
    original = git(["rev-parse", "HEAD"], repo).strip()
    try:
        git(args, repo, on_spawn=on_spawn)
        if method == "squash" and message is not None:
            git(["commit", "-m", message], repo, on_spawn=on_spawn)
    except WorktreeError:
        if detached:
            # The integration checkout owner handles abort and reattachment,
            # including recovery after a process exit.
            raise
        if method == "merge-commit":
            git(["merge", "--abort"], repo, check=False)
        # Squash and fast-forward merges do not write MERGE_HEAD.
        git(["reset", "--merge", original], repo)
        raise
    return git(["rev-parse", "HEAD"], repo).strip()


def export_commit_patch(wt: Worktree, sha: str, path: Path) -> Path:
    """Export a committed change without decoding its contents."""
    try:
        path.write_bytes(_git_bytes(["format-patch", "-1", "--stdout", sha], wt.repo, {0}))
    except OSError as exc:
        raise WorktreeError(f"{path}: {exc}") from exc
    return path


@dataclass
class AuditResult:
    head_moved: bool
    changed: list[str]
    round_changed: list[str]
    forbidden: list[str]
    too_many: bool
    violations: list[str]
    ignored: list[str]

    @property
    def ok(self) -> bool:
        return not self.violations


def glob_match(path: str, pattern: str) -> bool:
    regex = ""
    i = 0
    while i < len(pattern):
        if pattern[i:i + 2] == "**":
            i += 2
            if i < len(pattern) and pattern[i] == "/":
                regex += "(?:[^/]+/)*"
                i += 1
            else:
                regex += ".*"
        else:
            char = pattern[i]
            regex += "[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char)
            i += 1
    return re.fullmatch(regex, path, flags=re.IGNORECASE | re.DOTALL) is not None


def audit(before: Snapshot, after: Snapshot, forbidden_paths: list[str],
          max_changed_files: int, ignore: set[str] | frozenset[str] = frozenset(),
          artifact_paths: list[str] | tuple[str, ...] = ()) -> AuditResult:
    paths = before.files.keys() | after.files.keys()
    ignore = set(ignore) | {p for p in paths if any(glob_match(p, g) for g in artifact_paths)}
    ignored = sorted(paths & ignore)
    changed = sorted(after.files.keys() - ignore)
    missing = object()
    round_changed = sorted(p for p in paths - ignore
                           if before.files.get(p, missing) != after.files.get(p, missing))
    forbidden = [p for p in changed if any(glob_match(p, g) for g in forbidden_paths)]
    head_moved = before.head != after.head
    too_many = len(changed) > max_changed_files
    violations = []
    if head_moved:
        violations.append(f"HEAD moved from {before.head} to {after.head}")
    if forbidden:
        violations.append(f"Forbidden paths changed: {', '.join(forbidden)}")
    if too_many:
        violations.append(f"Changed {len(changed)} files; maximum is {max_changed_files}")
    return AuditResult(head_moved, changed, round_changed, forbidden, too_many, violations, ignored)


def diff_bytes(wt: Worktree, *, stat: bool = False,
               exclude: set[str] | frozenset[str] = frozenset(),
               artifact_paths: list[str] | tuple[str, ...] = ()) -> bytes:
    """Raw diff: source files may be GBK or other non-UTF-8 encodings.

    `exclude`: repo-relative paths to leave out (e.g. the task's validation outputs).
    `artifact_paths`: case-insensitive globs evaluated with glob_match.
    """
    if artifact_paths:
        tracked = git(["diff", "--name-only", "-z", "--no-renames", wt.base_commit, "--"],
                      wt.path).split("\0")
        exclude = set(exclude) | {p for p in [*tracked, *_untracked(wt)]
                                  if p and any(glob_match(p, g) for g in artifact_paths)}
    options = ["--no-ext-diff", "--no-textconv", "--no-color"]
    options += ["--stat"] if stat else ["--binary", "--src-prefix=a/", "--dst-prefix=b/"]
    excluded = [f":(exclude,literal){path}" for path in sorted(exclude)]
    excluded.append(f":(top,exclude,icase){ORCH_TMP}/**")
    parts = [_git_bytes(["diff", *options, wt.base_commit, "--", ".", *excluded], wt.path, {0})]
    for name in sorted(set(_untracked(wt)) - set(exclude)):
        parts.append(_git_bytes(["diff", "--no-index", *options, "--", "NUL", name],
                                wt.path, {0, 1}))
    return b"".join(parts)


def diff_files(wt: Worktree, *, exclude: set[str] | frozenset[str] = frozenset(),
               artifact_paths: list[str] | tuple[str, ...] = ()) -> list[bytes]:
    """Split the raw patch at file headers, preserving every byte including binary hunks."""
    patch = diff_bytes(wt, exclude=exclude, artifact_paths=artifact_paths)
    return [part for part in re.split(rb"(?m)(?=^diff --git )", patch) if part]


def diff(wt: Worktree, *, stat: bool = False,
         exclude: set[str] | frozenset[str] = frozenset(),
         artifact_paths: list[str] | tuple[str, ...] = ()) -> str:
    """Diff for display; undecodable bytes are replaced. Use export_patch for an applicable patch."""
    return diff_bytes(wt, stat=stat, exclude=exclude, artifact_paths=artifact_paths).decode("utf-8", errors="replace")


def export_patch(wt: Worktree, path: Path,
                 exclude: set[str] | frozenset[str] = frozenset()) -> Path:
    try:
        path.write_bytes(diff_bytes(wt, exclude=exclude))
    except OSError as exc:
        raise WorktreeError(f"{path}: {exc}") from exc
    return path
