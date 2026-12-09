# M5-04a: Agents view and per-task session history

Read first: `specs/_conventions.md`, `DESIGN.md` §2 (驱动死亡与恢复: meta `children`), §6, §7.1 (TUI bullet), then `src/orch/web/api.py` (`list_agents`, `list_tasks`), `src/orch/scheduler.py` (`driver_alive`, `active_drivers`), `src/orch/config.py` (`Limits.max_parallel_workers`, `Project.max_parallel_tasks`), and the whole of `src/orch/tui/` plus `tests/test_tui.py`. Read nothing else unless you need a signature.

## Background
Users confuse tasks, sessions and agents. In orch: a **task** lives from submit to merge; it normally has **one worker session** reused by every round and rework (`exec resume`), replaced only by a sessionless restart; an **agent** is the worker process running one round right now (meta `children` entry with `role: "worker"`, recorded since R-01), started by the task's **driver** (`orch _drive`). Today `/api/v1/agents` lists drivers only, with no model, session or activity, and the TUI has no agents view.

## 1. Richer agent data (`web/api.py`) — additive, keep existing fields
`list_agents(config, store)` (add the `config` parameter; update the two call sites) returns one entry per live driver with the existing fields plus:
- `project`, `title`, `profile`, `model`, `effort` (from `config.profiles[meta profile]`; `None` if unknown), `round`, `session` (meta), `validation_mode`.
- `worker`: for each meta `children` entry whose pid is alive **and** whose `create_time` matches `created` (±1 s): `{pid, role, started, elapsed_s, cpu_percent, rss_mb, tree: [{pid, name, rss_mb}]}` (the child's descendants); `role` is `worker` / `build` / a test name / `sandbox_preflight`. `None` when nothing runs (e.g. between steps).
- `tokens_billable` and `tokens_cycle` (`tokens_billable - budget_base`), `budget` (`token_budget_per_task`).
- `last_activity`: the newest `codex_event` (or `build` / `test` / `state`) of the current round as `{ts, type, kind, summary}` — `summary` is a short one-line text (command / changed paths / error / build result). Read the tail of `events.jsonl` only (last 64 KiB) so this stays cheap.
New `slots(config, store) -> {global: {limit, used}, projects: {name: {limit | None, used, waiting}}}`, exposed as `GET /api/v1/slots` (read-only, also under `/api/`). `waiting` = tasks in `WAITING_STATES` without a live driver.

## 2. Session history (`web/api.py`, used by the TUI Overview)
`task_sessions(store, task_id) -> list[{session, rounds: [int], first_ts, last_ts, profiles: [str], restarted: bool}]` from the task's `codex` events (each carries `session`, `profile`, `round`) plus `state` events with `restart: true`; exposed as `GET /api/v1/tasks/<id>/sessions`.

## 3. TUI
- `data.py`: both backends get `list_agents()` (already partially there — extend to the new shape), `slots()`, `task_sessions(task_id)`.
- View tabs become `Tasks | Gantt | Agents <used>/<limit>` (the counter updates live). `g` keeps toggling Tasks/Gantt; new key `w` (workers) opens Agents; clicking any tab works; the active view is persisted per project tab (`View.mode: "tasks" | "gantt" | "agents"`, replacing `gantt: bool` — migrate old state files where `gantt: true` → `mode: "gantt"`).
- **Agents view** (full width; task list collapsed by default like the gantt; `b` toggles it — persist `sidebar_agents`):
  - Top: slot line, e.g. `slots 1/2 · cpp-app 1/1 (full) · waiting 2`.
  - Table, one row per live driver: light (phase spinner as in the task list), task id, project, phase (state), `r<round>`, `model / effort`, short session (first 8 chars), elapsed (human duration of the worker if running, else of the driver), tokens this cycle / budget (red when over), worker RSS, and `last_activity.summary` truncated to the remaining width. Filtered by the current project tab (`All` shows all).
  - Below the table, for the highlighted row: the worker's process tree (`codex.exe 4120 ─ node 4188 ─ powershell 5012 ─ rg 5090`, with RSS), the full last activity, and the session id.
  - Keys: `Enter` opens the task (switches to Tasks view, Overview page, task selected), `l` opens the task on its Log page, `x` aborts (same confirmation and ops path as in the Tasks view).
  - Empty state: `No agents running · slots 0/2 · waiting 0` and, if tasks are waiting, which ones and why (global limit / project limit / dependencies).
- **Overview** gains a "Sessions" section: one line per session — short id, rounds (`r1–r3`), profiles used, `restarted` marker; a hint line when more than one session exists ("context was not carried over between these sessions").
- Help (`?`) lists `w`.

## 4. Tests
- `api.list_agents`: driver alive with a live worker child (spawn a short sleeper, record it in meta `children` with its create_time) → worker fields, tree, model/effort from the profile; stale child (create_time mismatch) → `worker: None`; `last_activity` from the newest codex_event; reads only the tail (a large events file stays fast).
- `api.slots`: global/project usage and waiting counts with `max_parallel_tasks` set and unset.
- `api.task_sessions`: one session over several rounds; restart produces a second session marked `restarted`; profiles per session.
- HTTP: `/api/v1/slots`, `/api/v1/tasks/<id>/sessions`.
- TUI pilot: Agents tab shows `n/limit`; `w` opens it; rows show model/session/activity; `Enter` and `l` jump to the task; `x` goes through the confirmation; empty state text; Overview shows the Sessions section; old state file with `gantt: true` opens in the Gantt view.
- Existing tests keep passing (update call sites of `list_agents`).

## Files
modify `src/orch/web/api.py`, `src/orch/web/server.py` (routes and the `list_agents` call), `src/orch/tui/*.py` as needed, `tests/test_web_api.py`, `tests/test_tui.py`; create test files if useful.
