# M2-05: retryable approval, manual "mark merged", and cleanup of sandbox-owned files

Read first: `specs/_conventions.md`, `DESIGN.md` §3, then `src/orch/cli.py` (`_approve`, `_clean`, approve/clean argument parsing), `src/orch/worktree.py` (`commit_all`, `export_commit_patch`, `merge_into_base`, `remove_worktree`, `open_worktree`, `git`), `src/orch/workers/__init__.py` + `src/orch/workers/codex.py` (`supports_sandbox_exec`, `sandbox_exec`), `src/orch/doctor.py` (where it removes its probe worktree). Read nothing else unless you need a signature.

## Background (measured on Windows, generic form)
The Codex `workspace-write` sandbox runs commands as a separate local account. Python ≥ 3.13 `tempfile.mkdtemp()` / `os.mkdir(mode=0o700)` on Windows creates a directory with a protected owner-only ACL, so directories that sandboxed test runs create under the worktree (e.g. `.orch-tmp/tmpXXXX`) cannot be read, deleted, reset (`icacls /reset`) or taken over (`takeown`) by the normal user without admin rights. They **can** be deleted by running the deletion inside the sandbox again (`codex sandbox -c sandbox_mode=workspace-write -- cmd /c rd /s /q <dir>` with `cwd` at or above the dir) — zero model tokens. Today `orch approve` commits and merges, then `remove_worktree` raises on such a directory, the command aborts with the task still `awaiting_human`, and re-running approve fails again (nothing to commit / already merged).

## 1. Sandbox-assisted removal (`worktree.py`, `cli.py`, `doctor.py`)
```python
SandboxDelete = Callable[[Path, Path], bool]   # (target, cwd) -> True if the sandbox command exited 0

def remove_worktree(wt: Worktree, *, sandbox_delete: SandboxDelete | None = None) -> None
```
Order: (1) current behaviour (`git worktree remove --force` + directory removal); on failure and if `sandbox_delete` is given: (2) `sandbox_delete(wt.path / ORCH_TMP, cwd=wt.path)` if that dir exists, then retry (1); (3) still failing → `sandbox_delete(wt.path, cwd=wt.path.parent)`, then `git worktree prune` in the main repo; (4) still exists → raise `WorktreeError` naming the path and the first undeletable entry. Never delete the branch here.
- CLI helper `_sandbox_delete(config, project) -> SandboxDelete | None`: uses the project's default-profile worker if it `supports_sandbox_exec()`; runs `["cmd", "/c", "rd", "/s", "/q", str(target)]` with `sandbox=project.sandbox`, no timeout beyond 120 s, log to `<data_dir>/logs/sandbox-delete.log` (append-safe: new file per call with a timestamp suffix is fine). Returns False on any exception.
- Use it in `_approve`, `_clean`, and doctor's probe-worktree cleanup.

## 2. Retryable `orch approve` (`cli.py`)
`_approve` must be safe to re-run after any partial failure. Allowed states: `awaiting_human` (as today). Steps, each skipped when already done:
1. **Commit**: if meta `commit` is set and that commit exists and is reachable from the task branch (`git merge-base --is-ancestor <commit> <branch>` in the main repo) → skip. If the worktree still exists and has worker changes beyond that commit, stop with exit 2 explaining the mismatch (do not guess). Otherwise commit as today.
2. **Patch**: re-export if `approved.patch` is missing.
3. **Merge** (`--merge`): skip if the branch is already an ancestor of `base_branch` (`git merge-base --is-ancestor <branch> <base_branch>`); record meta `merge_commit` = current base tip in that case with `merge_skipped: "already merged"`. Otherwise merge as today.
4. **Remove worktree** (unless `--keep-worktree`): skip if the directory is already gone (then `git worktree prune`). Otherwise `remove_worktree(wt, sandbox_delete=...)`. **A failure here must not fail approval**: print a warning to stderr, append an `error` event `{reason: "worktree_cleanup_failed", message}`, set meta `worktree_removed: false, cleanup_pending: true`, continue.
5. Transition to `merged` (fields `commit, merged`), `human` event `{action: "approve", commit, merged, patch, skipped: [<step names skipped>], cleanup_pending}`, write handoff note and report as today. Exit 0.
- When the worktree is already gone, `open_worktree` must not be required for steps 1–3 (operate on the main repo and the branch). Confirmation summary (TTY) uses `git diff --stat <base_commit> <branch>` in the main repo when there is no worktree.
- Commit/merge failures keep today's behaviour: exit 2, state unchanged, details recorded.

## 3. `orch approve ID --mark-merged [--commit SHA] [--yes]` (`cli.py`)
For changes the human merged by other means. Same guard as approve (it **is** the approve subcommand, so the existing deny rules and hook already block agents), same TTY confirmation / `--yes` rule. Allowed in `awaiting_human`. `--commit` (or meta `commit`, or the branch tip) must be an ancestor of `base_branch` → else exit 2. Transition to `merged` with `{commit, merged: true, manual: true}`, `human` event `{action: "mark_merged", commit}`; then worktree removal as in step 4 (non-fatal), handoff note, report. Mutually exclusive with `--merge` / `--message`.

## 4. `orch clean ID` (`cli.py`)
Use the sandbox-assisted removal; on success clear `cleanup_pending`. `orch status`/report: show `cleanup pending` for merged tasks with `cleanup_pending: true` (one marker, no new columns needed beyond appending to WAITING column text or report line — choose the report line plus a `-` free `CLEANUP` marker in the status WAITING column).

## 5. Tests
- `remove_worktree`: simulate an undeletable `.orch-tmp` child (monkeypatch the removal function to fail until a fake `sandbox_delete` is called) → fake called with `(wt/.orch-tmp, wt)`, then success; escalation to whole-worktree sandbox delete + `git worktree prune`; final failure raises naming the path; no `sandbox_delete` → raises as today.
- approve retry: (a) first run fails at removal (fake) → state `merged`, exit 0, `cleanup_pending: true`, error event; (b) state `awaiting_human` with commit already on branch and worktree gone → approve skips commit, re-exports patch, `--merge` merges; (c) branch already merged into base → merge skipped, `merge_skipped` recorded; (d) worktree has extra changes beyond recorded commit → exit 2, state unchanged; (e) idempotent second invocation after success → exit 2 "cannot approve state merged" (unchanged rule).
- mark-merged: success when commit is an ancestor of base; refusal otherwise; refusal combined with `--merge`; non-TTY needs `--yes`.
- clean clears `cleanup_pending` on success.
- The approve guard hook still blocks `... approve X --mark-merged` (add a case to `tests/test_hook_deny_approve.py`).

## Files
modify `src/orch/worktree.py`, `src/orch/cli.py`, `src/orch/doctor.py`, tests (`tests/test_worktree.py`, `tests/test_approve.py`, `tests/test_hook_deny_approve.py`, others only as needed).
