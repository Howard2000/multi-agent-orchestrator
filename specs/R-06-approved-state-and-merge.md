# R-06: `approved` state, a separate human-only merge step, detected manual merges

Read first: `specs/_conventions.md`, `DESIGN.md` §2, §6, §7.1 (权限分级), §8, then `src/orch/states.py`, `src/orch/ops.py` (`approval_preview`, `_merge_approval`, `approve`), `src/orch/worktree.py` (`merge_dir`, `check_merge_target`, `merge_into_base`, `rebase_task`, `create_worktree`), `src/orch/recovery.py`, `src/orch/scheduler.py`, `src/orch/events.py`, `src/orch/claude_hook.py`, `src/orch/claude_setup.py` (deny rules), the `approve` / `clean` / `status` parts of `src/orch/cli.py`, `src/orch/plan/progress.py` and `src/orch/plan/gantt.py` (how states map to actual end), `src/orch/web/server.py` (POST routes only), `src/orch/assets/web/app.js` (state columns/badges only), and in the TUI `src/orch/tui/view.py` (`light`, groups), `src/orch/tui/dialogs.py` (`ApproveDialog`), `src/orch/tui/app.py` (actions). Read nothing else unless you need a signature.

## Background (real usage)
- Approving without merging moves the task to `merged` with meta `merged: false`. In lists it looks merged; dependants are released by the scheduler (it checks `state == merged`) although the code is not in the base branch; and when the user later merges by hand nothing records it (a real task is in this state right now: its commit is in its base branch through a manual `git merge`, while orch still says `merged: false`).
- The TUI approve dialog's "Merge into base" checkbox is unchecked by default, so a user who meant to merge easily approves without merging.

## 1. New state `approved` (`states.py`)
- `APPROVED = "approved"`: committed on the task branch and patch exported, **not** in the base branch. Not terminal, not running, not waiting.
- Transitions: `awaiting_human → approved | merged | changes_requested` (as today plus approved), `approved → merged | abandoned` only (no `failed`, no rework). Adjust `allowed_targets` so the generic "any non-terminal → failed/abandoned" rule does not add `failed` for `approved`.
- Dependencies: unchanged code path — dependants still require `merged`; add a test proving an `approved` dependency keeps them waiting.

## 2. Approve and merge operations (`ops.py`, `cli.py`)
- `ops.approve(..., merge=False)` now ends in `approved` (meta `merged: false`); with `merge=True` it ends in `merged` as today. `--mark-merged` works from `awaiting_human` **and** `approved` (→ `merged`, `merged_via: "manual"`).
- New `ops.merge_preview(config, store, task_id)` (state must be `approved`; returns branch, recorded base, merge method, `merge_dir`, the merge dir's current branch, `merge_ready: bool`, `not_ready_reason: str | None`, diffstat of the recorded commit against base) and `ops.merge(config, store, task_id, *, method=None, by)`: merges the recorded task branch into the recorded base in `merge_dir` (same checks and rollback as approve's merge). `method` defaults to the project `merge_method`. For `rebase` when the task worktree is gone: create a temporary worktree of the task branch under `worktree_root/<id>.rebase`, rebase there, remove it afterwards (also on failure). On success → `merged` with `merged_via`, `merge_commit`, `merge_dir`; on failure stay `approved`, append `error {reason: "merge_failed"}`.
- `approval_preview` gains `merge_ready` / `not_ready_reason` (ready = merge dir is on the base branch and has no dirty tracked files; reasons: "D:/x is on branch p2", "D:/x has uncommitted tracked changes", the prune error).
- CLI: `orch merge ID [--method merge-commit|squash|rebase|ff-only] [--yes]` — human-only like approve: non-TTY without `--yes` refuses; otherwise print the preview and require typing the task id. Output names the merge directory.
- `orch status` / reports show `approved` as its own state.

## 3. One merge event for every merge (`events.py`, `ops.py`, `recovery.py`)
- New event type `merge`: `{by, method, merge_dir, commit, base, source}` where `source` is `approve` (approve --merge), `merge` (the merge op), `detected` (see §4) or `manual` (`--mark-merged`). Appended in addition to the existing `human` events.

## 4. Detect manual merges (`recovery.py`, called from `schedule()` like `reconcile`)
- For each `approved` task, at most once per 60 s per task (remember the last check time in memory, not in meta): if the recorded commit (meta `commit`, else the branch tip) is an ancestor of `refs/heads/<recorded base>` → transition `approved → merged` with `merged_via: "detected"`, meta `merged: true`, `merge_commit` = current base tip, and a `merge` event with `by: "auto"`, `source: "detected"`.
- **Migration** (once per task, meta flag `r06_migrated: true`): tasks in `merged` with `merged: false` and not `manual`: if the recorded commit is in the base → set `merged: true`, `merged_via: "detected"` and append a `merge` event (`source: "detected"`, `migrated: true`); otherwise move them to `approved` (a `state` event with `migrated: true`; allowed only through a dedicated migration helper, not through `check_transition`). Tasks without a recorded commit are left unchanged and flagged `r06_migrated`.

## 5. Human-only guard and HTTP
- `claude_hook.py`: also block `orch merge` with the same tolerant matching as `approve` (options before the subcommand, `orch.cli`, `orch.exe`, quotes); message "`orch merge` is human-only". Tests mirror the approve cases.
- `claude_setup.py`: add deny rules for `orch merge` alongside `orch approve` (Bash and PowerShell patterns), and the generated skill text says Claude never runs approve or merge.
- No HTTP route for merge (extend the existing "no L2 over HTTP" test to `merge`).

## 6. TUI
- Light for `approved`: `◇` cyan, own group `approved` in the state-group filter; not "needs me"; **not** hidden by the "show done" toggle (they still need a merge), unlike `merged` / `abandoned`.
- Approve dialog: the "Merge into base" checkbox defaults to **checked when `merge_ready`**, unchecked otherwise with the `not_ready_reason` shown; the confirm button reads `Approve & merge` or `Approve (no merge)` following the checkbox.
- New action `m` (Tasks view, state `approved`): merge dialog = merge preview + method select (default project method) + type the exact id; runs `ops.merge(..., by="tui")` in-process (never over HTTP). Help lists `m`.
- Overview shows `Approved, not merged — press m to merge` for approved tasks.

## 7. Web board (`assets/web/app.js`)
- Show `approved` tasks with their own badge/column label ("approved · not merged"), no new behaviour.

## 8. Tests
- States: new transitions allowed/denied (`approved → failed` rejected).
- ops: approve without merge → `approved`; with merge → `merged` + `merge` event; mark-merged from approved; `merge` op for all four methods using temp repos (base checked out in the main repo and in a linked worktree), rebase with the task worktree removed (temporary worktree created and cleaned up, also on conflict), failure keeps `approved`; `merge_preview` / `approval_preview` readiness and reasons.
- Detection: approved task merged by hand in a temp repo → becomes `merged` on the next schedule pass with `source: detected`; rate limit (second pass within 60 s does not re-check); migration of old `merged`/`merged: false` records both ways and only once.
- Scheduler: an `approved` dependency keeps a dependant waiting; after detection the dependant is released.
- Hook: `orch merge` variants blocked, unrelated commands containing the word "merge" (e.g. `git merge`) allowed.
- CLI `orch merge`: non-TTY refusal, typed-id confirmation, output names the merge dir.
- TUI pilot: approve dialog default checked/unchecked by readiness and button label; `m` merge flow; `◇` light and group; Overview hint.
- Existing tests updated where they asserted `merged` after a no-merge approve.

## Files
modify `src/orch/states.py`, `src/orch/ops.py`, `src/orch/worktree.py` (only if a helper for the temporary rebase worktree belongs there), `src/orch/recovery.py`, `src/orch/scheduler.py` (call site), `src/orch/events.py`, `src/orch/cli.py`, `src/orch/claude_hook.py`, `src/orch/claude_setup.py`, `src/orch/pipeline.py` (report wording), `src/orch/plan/progress.py` / `gantt.py` if they special-case states, `src/orch/web/server.py` (only the no-route test support if needed), `src/orch/assets/web/app.js`, `src/orch/tui/view.py`, `src/orch/tui/dialogs.py`, `src/orch/tui/app.py`, and tests (`tests/test_states.py`, `tests/test_ops.py`, `tests/test_approve.py`, `tests/test_recovery.py`, `tests/test_scheduler.py`, `tests/test_hook_deny_approve.py`, `tests/test_claude_setup.py`, `tests/test_tui.py`, `tests/test_web_write.py`, `tests/test_web_assets.py`); you may create `tests/test_merge_op.py`.
