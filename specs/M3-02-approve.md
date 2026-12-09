# M3-02: `orch approve` (human-only merge) and cleanup

Read first: `specs/_conventions.md`, `DESIGN.md` §3.5 and §8, then `src/orch/cli.py`, `src/orch/worktree.py`, `src/orch/store.py`, `src/orch/pipeline.py` (build_report). Read nothing else unless you need a signature.

## Goal
After the reviewer passed a task (`awaiting_human`), a **human** approves it. Approval turns the worktree changes into a commit on the task branch and records a patch; merging into the base branch is opt-in. Claude Code is denied this command by permission rules; the command itself also requires an explicit human confirmation.

## 1. `worktree.py`
```python
def commit_all(wt: Worktree, message: str, *, exclude: set[str], exclude_globs: list[str],
               author: str | None = None) -> str        # returns the new commit sha
```
- Stage exactly the worker's changes: every path from `changed_files(wt)` that is not in `exclude`, does not match `exclude_globs` (glob_match), and is not under `.orch-tmp/`. Use `git add -A -- <paths>` in chunks (avoid command-line length limits; ~100 paths per call), deleted paths included (`git add -A` handles removals).
- If nothing is staged → WorktreeError("nothing to commit").
- `git commit -m <message>` (pass `--author` if given). Use `-c core.quotepath=false`. Never `--no-verify`.
- Must not modify files' bytes (no autocrlf surprises: do not pass any eol options; just commit what is there).

```python
def merge_into_base(repo: Path, branch: str, base_branch: str) -> str   # returns merge result sha
```
- Only if the main repo's current branch is `base_branch` and it has no staged/unstaged changes to **tracked** files (untracked files are fine): `git merge --no-ff --no-edit <branch>`. Otherwise WorktreeError explaining why (current branch / dirty tracked files). On merge conflict: `git merge --abort` and raise.

## 2. `orch approve ID [--merge] [--keep-worktree] [--message MSG] [--yes]`
- Allowed only in `awaiting_human`; otherwise exit 2 naming the state.
- Confirmation: if stdin is a TTY and `--yes` is not given, print a summary (title, branch, `diff --stat` excluding validation outputs/artifacts) and require the user to type the task id; anything else → exit 2 "not approved". If stdin is not a TTY, `--yes` is required (exit 2 otherwise). (Claude Code is additionally blocked by a deny rule; this is defence in depth.)
- Steps:
  1. `commit_all(wt, message or f"{id}: {title}", exclude=validation_outputs, exclude_globs=artifact_paths)` → sha; store meta `commit`.
  2. Export the commit as a patch: `git format-patch -1 --stdout <sha>` (bytes) → `<task dir>/approved.patch`; store meta `patch`.
  3. If `--merge`: `merge_into_base(repo, branch, base_branch)`; store meta `merge_commit`.
  4. Unless `--keep-worktree`: `remove_worktree(wt)` (keep the branch; never delete it here). Store meta `worktree_removed: true`.
  5. Transition `awaiting_human → merged` with fields `{commit, merged: bool}`; append a `human` event `{action: "approve", commit, merged, patch}`; rewrite `report.md`.
- Any failure in steps 1–3 → exit 2, state unchanged (if the commit was already created, keep it and record meta `commit`; report what happened).
- Output: commit sha, patch path, merge result, and the `git merge orch/<id>` hint when not merged.

## 3. `orch clean ID [--delete-branch]`
For terminal tasks (`merged`, `failed`, `abandoned`): remove the worktree if it still exists (`remove_worktree`), optionally delete the branch (only with `--delete-branch`; refuse for `merged` tasks whose branch is not merged into base — check `git branch --merged <base_branch>`). Leaves the task record in place. Exit 2 for non-terminal tasks.

## 4. Tests (temp git repos; no Codex needed — build records directly or use the pipeline test helpers)
- commit_all: stages worker changes only (validation outputs, artifact globs and `.orch-tmp` excluded), handles deletions and Chinese/space paths, nothing-to-commit error; bytes of a CRLF file and a UTF-8-BOM file unchanged in the commit.
- approve: wrong state → 2; non-TTY without `--yes` → 2; success → merged state, commit on branch, patch file applies cleanly with `git apply --check` onto base, worktree removed, branch kept; `--keep-worktree`.
- `--merge`: success when base checked out and clean (untracked files present are fine); refusal when base not checked out or tracked files dirty; conflict → aborted and error, state unchanged.
- clean: terminal only; `--delete-branch` refusal for unmerged merged-state branch.

## Files
modify `src/orch/worktree.py`, `src/orch/cli.py`, tests (`tests/test_worktree.py`, `tests/test_cli.py` or new `tests/test_approve.py`).
