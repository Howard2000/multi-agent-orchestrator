# M1-05: worktree isolation, audit, diff

Read first: `specs/_conventions.md`, `DESIGN.md` §3 (items 1, 4, 5).

## Files
- create `src/orch/worktree.py`
- create `tests/test_worktree.py`

All git calls go through `git.exe` via subprocess with an argument list (never msys tools: on this machine they read encrypted bytes). Use `git -c core.quotepath=false ...`, decode UTF-8. Tests create real temporary repos with `git init` in `tmp_path` (set `user.name`/`user.email` locally in the test repo; `-c init.defaultBranch=main`).

## API

```python
class WorktreeError(Exception): ...          # includes the git command and its stderr

def git(args: list[str], cwd: Path, *, check: bool = True) -> str

@dataclass
class Worktree:
    repo: Path; path: Path; branch: str; base_commit: str; isolated: bool   # isolated False for in-place

def create_worktree(repo: Path, worktree_root: Path, task_id: str, base_ref: str) -> Worktree
    # base_commit = rev-parse base_ref; branch "orch/<task_id>"; path worktree_root/<task_id>
    # WorktreeError if the path or branch already exists; creates worktree_root if needed
    # git worktree add -b orch/<id> <path> <base_commit>
def open_worktree(repo: Path, path: Path, branch: str, base_commit: str) -> Worktree     # re-attach from stored meta
def in_place(repo: Path) -> Worktree           # path=repo, branch=current branch, base_commit=HEAD, isolated=False
def remove_worktree(wt: Worktree, *, delete_branch: bool = False) -> None   # no-op for in-place; `git worktree remove --force`

@dataclass
class Snapshot:
    head: str
    files: dict[str, str | None]   # every path that differs from base_commit (tracked modified/added/deleted + untracked not ignored)
                                   # → sha256 hex of current content, None if deleted. Paths repo-relative, forward slashes.

def snapshot(wt: Worktree) -> Snapshot
def changed_files(wt: Worktree) -> list[str]   # sorted keys of snapshot().files

@dataclass
class AuditResult:
    head_moved: bool               # HEAD changed between before and after (agent committed/reset/checked out)
    changed: list[str]             # cumulative vs base (after.files keys), sorted
    round_changed: list[str]       # paths whose hash differs between before and after (added, modified or reverted), sorted
    forbidden: list[str]           # changed paths matching forbidden_paths
    too_many: bool                 # len(changed) > max_changed_files
    violations: list[str]          # human-readable, empty when clean
    @property ok -> bool

def audit(before: Snapshot, after: Snapshot, forbidden_paths: list[str], max_changed_files: int) -> AuditResult
def glob_match(path: str, pattern: str) -> bool
    # forward-slash paths, case-insensitive; `*` = any chars except `/`, `?` = one char except `/`,
    # `**` = any number of path segments (incl. zero), so "**/*.sln" matches "a.sln" and "x/y/a.sln";
    # "Code/Lib/**" matches everything under Code/Lib. Implement your own translation to regex
    # (fnmatch does not treat ** or / correctly; PurePath.full_match needs 3.13+ but we support 3.11).

def diff(wt: Worktree, *, stat: bool = False) -> str
    # working tree vs base_commit, INCLUDING untracked files (as new-file diffs), without modifying
    # the index (do not use `git add -N`). For untracked use `git diff --no-index -- NUL <file>`
    # (exit code 1 means "differences", not an error). stat=True → `--stat` style summary.
def export_patch(wt: Worktree, path: Path) -> Path      # writes diff(wt) to path (UTF-8)
```

Detecting changes: tracked changes via `git diff --name-status -z <base_commit>` (working tree vs base, so later commits on the branch are still counted); untracked via `git ls-files --others --exclude-standard -z`. Hash file bytes with hashlib in Python.

## Tests (minimum)
- create_worktree: path/branch/base_commit correct, file content checked out; duplicate → WorktreeError; remove_worktree (+ delete_branch)
- snapshot/changed_files: modify, add untracked, delete, nested dirs, path with Chinese characters and spaces; ignored files excluded
- audit: clean; head_moved after a commit inside the worktree (and the committed file still appears in `changed`); round_changed only lists files touched between snapshots; forbidden match; too_many
- glob_match table: `**/*.sln`, `Code/Lib/**`, `*.props` (top level only), case-insensitivity, `?`
- diff includes modified and untracked files and does not change `git status` index state
- in_place works on the repo itself
