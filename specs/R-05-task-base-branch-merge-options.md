# R-05: per-task base branch (recorded and locked), merge method, branch naming, delete after merge

Read first: `specs/_conventions.md`, `DESIGN.md` §3, §4, §5, then `src/orch/taskspec.py`, `src/orch/config.py` (`Project`, project parsing), `src/orch/worktree.py` (`create_worktree`, `merge_into_base`, `commit_all`, `_ancestor` if present), `src/orch/ops.py` (`submit`, `approval_preview`, `approve`), `src/orch/pipeline.py` (`start_task`, the `create_worktree` call in `drive_task`), `src/orch/store.py` (`TaskStore.create`), the `clean` / `--delete-branch` code and the `submit` / `approve` parsers in `src/orch/cli.py`, the POST `submit` route in `src/orch/web/server.py`, `src/orch/doctor.py` (the base-branch checks only), and in the TUI `src/orch/tui/dialogs.py` (submit and approve dialogs), `src/orch/tui/view.py` (`overview`), `src/orch/tui/settings.py` (project fields). Read nothing else unless you need a signature.

## Background (real usage, generic form)
A project has a trunk and several long-lived topic branches cut from it; different tasks must start from (and merge back into) different topic branches. Today `base_branch` exists only per project, so the user edits the project config before each such task and back afterwards. Worse, `approve --merge` uses the **current** config's `base_branch`, not the branch the task started from: switching the config between submit and approve can merge a task into the wrong branch (only the "repo must have that branch checked out" check stands in the way). Merging is always `--no-ff`, the branch name is fixed to `orch/<id>`, and branches are kept after merge.

## 1. Per-task base branch, recorded at submit and locked
- Task frontmatter gains optional `base_branch: <name>` (nonempty string). `TaskStore.create` keeps it in the stored frontmatter.
- `submit` gains `--base BRANCH` (CLI), `base_branch` (ops, `POST /api/v1/tasks` body, TUI submit dialog — prefilled with the frontmatter value or the project default). Precedence: explicit argument > frontmatter > `project.base_branch`.
- At submit, verify the branch resolves (`git rev-parse --verify --end-of-options <b>^{commit}` in the project repo) and is a valid branch name (`git check-ref-format --branch <b>`); otherwise fail with a clear message (`OpsError` 400 / exit 2) and create nothing.
- Record meta `base_branch` (and include it in the `human` submit event). From then on **every** step uses the recorded value: worktree creation in `drive_task`, approval preview, `approve` (ancestor checks, "already merged" check, merge target), `--mark-merged` ancestor check, `clean --delete-branch` merged check, TUI Overview/approve dialog, handoff note.
- Tasks created before this change have no meta `base_branch`: fall back to `project.base_branch` (and show `(project default)` in the TUI).
- `approve --merge` keeps requiring that the main repo has the recorded base branch checked out and clean; the error now names the branch and suggests `git -C <repo> switch <branch>`.
- `doctor`'s base-branch check is unchanged (project default).

## 2. Project-level merge options (`config.py`, `worktree.py`, `ops.py`)
New optional project keys:
- `branch_name: str` — template for the task branch, default `"orch/{id}"`; placeholders `{id}`, `{project}`, `{base}` (base with `/` kept). Validate at config load that the rendered name for a sample id passes `git check-ref-format --branch` rules (implement the documented rules in Python; do not shell out at load time), and at submit check the actual name with git. The branch name used is recorded in meta `branch` (already) so later template changes do not affect existing tasks.
- `merge_method: merge-commit | squash | rebase | ff-only`, default `merge-commit` (today's `git merge --no-ff --no-edit`).
  - `squash`: `git merge --squash <branch>` then `git commit -m "<id>: <title>"` on the base branch (message overridable by `approve --message`). The task branch is then **not** an ancestor of base, so record meta `merged_via: "squash"` and treat a task with `merged: true` as merged for `clean --delete-branch`.
  - `ff-only`: `git merge --ff-only <branch>`; if the base moved on, fail with "base branch has new commits; use merge-commit or rebase" (state unchanged).
  - `rebase`: in the task worktree (before cleanup), `git rebase <base>`; on conflict `git rebase --abort` and fail with the conflicting paths (state unchanged); then `git merge --ff-only <branch>` in the main repo. If the worktree is already gone, fail with a clear message.
  - Every failure path restores the main repo (`merge --abort` / `reset --merge` as appropriate) and leaves the task in `awaiting_human`, as today.
- `delete_branch_after_merge: bool`, default `false`: after a successful merge and worktree cleanup, delete the task branch (`git branch -D`; safe because the merge was verified). If cleanup is pending (worktree could not be removed), skip and record `branch_delete_pending: true`; `orch clean` retries it.
- `approve` output and the `human` approve event record `merge_method` and `branch_deleted`.

## 3. TUI
- Submit dialog: `Base branch` input (prefilled as above; invalid → inline error from the ops call).
- Overview: `Branch    <branch> → <recorded base>` (or `<project base> (project default)` for old tasks).
- Approve dialog: target branch = recorded base; show merge method; when "merge" is checked and the repo's current branch differs, show that before the user confirms.
- Settings › Project › Repository: add `branch_name`, `merge_method` (Select), `delete_branch_after_merge` (Switch).

## 4. Tests (temp git repos; no Codex)
- Taskspec: `base_branch` accepted / rejected (empty, non-string).
- Submit precedence (arg > frontmatter > project); nonexistent branch and invalid name rejected without creating a task; meta and event record it; worktree created from that branch.
- Approve merges into the **recorded** base even after the project config's `base_branch` changed; refuses when the repo has a different branch checked out (message names the branch); old task without meta `base_branch` uses the project default.
- Merge methods: merge-commit (2 parents), squash (single commit on base with the task message, `merged_via`), ff-only success and "base moved" failure, rebase success and conflict abort (state unchanged, repo clean).
- `branch_name` template rendering and validation (bad template rejected at config load with the field name); recorded name unaffected by later template change.
- `delete_branch_after_merge` true/false; pending when cleanup fails; `orch clean` retries.
- API submit with `base_branch`; TUI submit dialog passes it; Overview shows recorded base and the project-default marker; Settings shows the new fields.

## Files
modify `src/orch/taskspec.py`, `src/orch/store.py`, `src/orch/config.py`, `src/orch/worktree.py`, `src/orch/ops.py`, `src/orch/pipeline.py`, `src/orch/cli.py`, `src/orch/web/server.py`, `src/orch/plan/handoff.py` (base shown in notes, if it shows branches), `src/orch/tui/dialogs.py`, `src/orch/tui/view.py`, `src/orch/tui/settings.py`, and tests (`tests/test_taskspec.py`, `tests/test_config.py`, `tests/test_worktree.py`, `tests/test_approve.py`, `tests/test_ops.py`, `tests/test_web_write.py`, `tests/test_tui.py`, `tests/test_tui_settings.py`).
