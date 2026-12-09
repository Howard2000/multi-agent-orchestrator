# M5-03a: `orch tui` — project tabs, filterable task list with status lights, overview, actions

Read first: `specs/_conventions.md`, `DESIGN.md` §7.1, then `src/orch/ops.py`, `src/orch/launch.py`, `src/orch/server_state.py`, `src/orch/web/api.py` (`list_tasks`, `task_detail`, `list_agents` — what they return), `src/orch/web/server.py` (routes only), `src/orch/states.py`, `src/orch/scheduler.py` (`RUNNING_STATES`, `WAITING_STATES`, `driver_alive`), the `_approve` function and the `approve` parser in `src/orch/cli.py`, `src/orch/config.py` (`Config`, `Project.tasks_dir`). Textual (>= 8) is installed in the venv; use its public API and `App.run_test()` for tests. Read nothing else unless you need a signature.

## Convention exceptions for this task
- Runtime dependency `textual` is allowed **only inside `src/orch/tui/`** (it is an optional extra `orch[tui]`; the reviewer edits `pyproject.toml`). `import orch.cli` must not import textual. `orch tui` without textual installed prints `orch tui needs the optional dependency: pip install "orch[tui]"` and exits 2.

## 1. Approve moves into the operations layer (`ops.py`, `cli.py`)
- `ops.approval_preview(config, store, task_id) -> ApprovalPreview{id, title, project, branch, base_branch, diffstat, rounds, review_rounds, last_review_verdict, tokens_billable}` — the information `_approve` shows before confirming (same diffstat logic, including the missing-checkout fallback).
- `ops.approve(config, store, task_id, *, merge=False, mark_merged=False, commit=None, keep_worktree=False, message=None, by) -> Approved{id, commit, patch, merged, merge_commit, marked_merged, skipped}` — the body of `_approve` after confirmation (state check, commit/patch/merge, cleanup, handoff note, report), recording `by` in the `human` event. Raises `OpsError(..., 409)` for a wrong state.
- `cli._approve` keeps its TTY check, prompt ("Type <id> to approve") and printed output, and calls the two ops with `by="cli"`. Existing approve tests must pass unchanged.
- **L2 stays off HTTP**: add a test asserting `src/orch/web/server.py` source does not contain `approve` (as an identifier/call) and that no POST route reaches it.

## 2. Data access (`src/orch/tui/data.py`)
One interface, two backends, chosen at start and re-checked every refresh:
- `ServerBackend` when `read_state(data_dir)` returns a live server: reads `GET /api/v1/tasks`, `/api/v1/tasks/<id>`, `/api/v1/agents`, `/api/v1/server`; L1 writes via `POST /api/v1/...` with the bearer token from `server.json`.
- `LocalBackend` otherwise: the same data straight from `TaskStore` / `orch.web.api` functions; L1 writes via `orch.ops` with `launch=orch.launch.launch_driver` bound to the config.
- Both: `by="tui"` for every write. **Approve always runs locally in-process** through `ops.approve` (never over HTTP), in both modes.
- `projects()` = configured project names; `submittable(project)` = `*.md` task specs in `config.project(p).tasks_dir` whose id is not yet in the store.
- Refresh by polling every 2 s (SSE comes in M5-03b). Network/read errors keep the last data and show a status-line warning.

## 3. Screen layout (`src/orch/tui/app.py`, widgets as needed)
```
┌ orch ───────────────────────────────────────────── server ● running · 2s ┐
│ Projects: [All 9] [cpp-app 7] [demo 2]           needs me ▲2   running 1/2 │
├─ Tasks ──────────────────────┬─ A-0025 · <title> ─────────────────────────┤
│ / filter: ____  state: All ▾ │ [Overview] Timeline Diff Log Report Events │
│ sort: attention ▾            │  ...overview fields...                     │
│ ◆ A-0025 awaiting_human  r2  │                                            │
│ ⠹ A-0027 coding          r1  │                                            │
├──────────────────────────────┴────────────────────────────────────────────┤
│ context actions …                     │ / filter  f state  o sort  p … ? q │
└───────────────────────────────────────────────────────────────────────────┘
```
- **Header**: project tabs with task counts (`All` + each configured project; keys `p` cycles, `1`..`9` jump); "needs me" count and "running n/limit" for the current tab; server indicator `● running · <seconds since last tick>` or `○ not running` (key `S` starts it via the existing start logic, then switches to `ServerBackend`).
- **Task list (left, ~32 columns)**: one row per task: light, id, state, `r<round>` or `-`; in the `All` tab also the project. Lights (pure function `light(task) -> (symbol, style)`):
  - needs me ◆ yellow: `awaiting_review`, `awaiting_human`, or alerts present (`over_budget`, audit warnings, `driver_dead`);
  - failed ✕ red: `failed`, or a running state whose driver is dead;
  - running: **animated braille spinner** `⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏` in green, ~100 ms per frame, all running rows in sync; fallback `●` when animation is off;
  - waiting ◐ blue: `queued`, `changes_requested`;
  - draft ○ grey; merged ✓ dim green; abandoned – dim grey.
- **Filter**: `/` focuses a text filter (case-insensitive substring of id or title); `f` opens a multi-select of groups (needs me, running, waiting, failed, draft, done); `h` toggles showing merged/abandoned (hidden by default).
- **Sort**: `o` cycles `attention` (light order ◆ ✕ running ◐ ○ ✓ –, then most recently updated) → `id` → `updated` → `created`.
- **Main area**: tab bar `Overview | Timeline | Diff | Log | Report | Events`. This task implements **Overview** only; the others show "coming in M5-03b". Overview shows: state with light, project, branch → base, profile (model / effort), round, review history (count and last verdict), tokens (total and this cycle / budget), validation results of the last round (build/tests/audit), dependencies with their states, last error or hint, changed files summary when available, worktree path.
- **Actions** (bottom bar shows only those valid for the selected task's state; keys work only when valid):
  - `s` submit: dialog listing `submittable(project)` (current project tab; in `All` ask for the project first), optional profile select, optional "ignore deps".
  - `x` abort: yes/no confirmation.
  - `r` reopen (state `failed`): dialog with reason text and optional profile select (default: keep).
  - `a` approve (state `awaiting_human`): modal showing `approval_preview` (title, branch → base, diffstat, rounds, review verdict, tokens), a "merge into base" checkbox (default off, same as the CLI), and a text input where the user must type the **exact task id**; the Approve button stays disabled until it matches. Runs `ops.approve(..., by="tui")` and shows the result or the error.
  - `?` help overlay with all keys; `q` quit.
- **Per-viewer state** in `<data_dir>/tui-state.json`: current project tab, and per project: selected task, filter text, state groups, show-done flag, sort, animation on/off (`A` toggles). Corrupt/missing file → defaults.
- Narrow terminals (< 100 columns) may simply hide the main area behind `Tab` switching; full responsive polish is M5-03b.

## 4. Command (`cli.py`)
- `orch tui [--project NAME]` (accepts global `--config`). Imports `orch.tui.app` lazily.

## 5. Tests (`tests/test_tui.py`, `tests/test_ops.py`)
- Pure functions: `light()` for every state/alert combination; filter (text + groups + show-done); sort orders; spinner frame sequence and fallback.
- Backends: `LocalBackend` against a temp store (list, detail, submittable, writes call ops with `by="tui"`); `ServerBackend` against a real `make_server` on port 0 with a token (reads + one POST); backend switch when the server appears/disappears.
- `App.run_test()` pilot: app starts with a temp config/store; tabs show counts; `/` + text filters the list; `o` changes order; selecting a row updates Overview; actions bar hides invalid actions; approve modal keeps the button disabled until the exact id is typed, then calls `ops.approve` (monkeypatched) with `by="tui"`; reopen dialog passes the chosen profile; state persisted to `tui-state.json` and restored.
- `ops.approval_preview` / `ops.approve` unit tests; existing CLI approve tests unchanged; the "no approve on HTTP" test.
- `orch tui` without textual (simulate ImportError) → message and exit 2.

## Files
create `src/orch/tui/__init__.py`, `src/orch/tui/app.py`, `src/orch/tui/data.py` (more modules under `src/orch/tui/` if useful), `tests/test_tui.py`; modify `src/orch/ops.py`, `src/orch/cli.py`, `tests/test_ops.py`, and tests only where needed. Do not edit `pyproject.toml`.
