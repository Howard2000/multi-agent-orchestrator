# M5-03b: TUI detail pages, project gantt, live updates, narrow layout

Read first: `specs/_conventions.md`, `DESIGN.md` §6, §7.1 (TUI bullet), §12, then the whole of `src/orch/tui/` (`app.py`, `data.py`, `view.py`, `dialogs.py`), `tests/test_tui.py`, `src/orch/web/api.py` (`task_detail`, `task_events`, `task_file`, `task_diff`, `project_progress`), `src/orch/web/sse.py` (`write_stream`, `EventStream.poll` — event shape), `src/orch/web/server.py` (GET routes only), `src/orch/plan/gantt.py` (`GanttRow`, `gantt_rows`, `to_json`). Read nothing else unless you need a signature.

M5-03a built the shell: project tabs, task list, Overview, actions. This task fills the remaining pages, adds the project gantt view, replaces polling with live updates where a server exists, and makes narrow terminals usable. Keep everything already working (keys, lights, actions, saved view state) and keep `textual` confined to `src/orch/tui/`.

## 1. Data access additions (`tui/data.py`, and the API where noted)
Both backends gain (server variant via HTTP, local variant via `orch.web.api` functions):
- `task_events(task_id, after=0, types=None) -> {"events", "next"}` (existing `GET /api/v1/tasks/<id>/events?after=&types=`).
- `task_file(task_id, category, name) -> str` (existing `GET /api/v1/tasks/<id>/files/<category>/<name>`).
- `task_diff(task_id, stat=False) -> str | None`: the worktree diff when the worktree exists; otherwise the content of the task's saved `approved.patch` (meta `patch`) when present; otherwise `None`. Add the patch fallback to `api.task_diff` itself (returning 404 only when neither exists) so the board benefits too; read the patch with the same size cap as `task_file`.
- `project_gantt(project) -> dict` (existing `GET /api/v1/projects/<p>/gantt`).
- Live updates: `ServerBackend.stream(since=None)` — a generator over `GET /api/v1/stream` (SSE) yielding `("task-event", {"task", "line", "event"})`, `("ready", ...)`, `("heartbeat", {})`; honour the `id:` token for resume (`?since=<token>`) after reconnects. `LocalBackend` has no stream (the app keeps polling for it).

## 2. Pages (main area tabs)
All pages render for the selected task, update incrementally (only fetch events after the last `next`), and keep their scroll position unless the user is at the bottom (then follow new content).
- **Timeline**: one line per state transition and per `codex` / `build` / `test` / `review` / `human` / `recovery` / `error` event: local time, round, label, duration where known (`duration_s`, or time until the next state change), and a proportional bar (█ blocks, coloured like the task lights by phase; failures red) scaled to the task's total time across the available width. Group by round with a round header.
- **Diff**: top: file list from the stat (path, +/-); below: the selected file's hunks with `+` green, `-` red, `@@` cyan, file headers bold. `j/k` or arrows move in the file list; `Enter` shows that file. Title line says whether it is the live worktree diff or the approved patch. `None` → "no diff available (worktree removed and no approved patch)".
- **Log**: the worker's activity as a readable feed from `codex_event` events (`command` with exit code, `file_change` paths, `error` messages) plus `build` / `test` results and the last round's final message (`rounds/r<N>.final.md` via `task_file`) when the round has ended. Running tasks follow live.
- **Report**: a selector of `report.md` (from `task_detail`), each `rounds/*.final.md`, each `reviews/*` file and the handoff note path if any; shows the chosen text (Markdown rendered with Textual's Markdown widget is fine; plain text fallback for large files).
- **Events**: raw events as a table (line, time, type, round, short summary); `t` opens a type filter (multi-select of event types present); `Enter` shows the full JSON of the selected event.

## 3. Project gantt view
- `g` toggles the main area between the task pages and the **gantt** of the current project tab (in `All`, one section per project). Persist the toggle in the view state.
- Data: `project_gantt(project)` (rows: `id, title, milestone, state, planned_start, planned_end, actual_start, actual_end, depends_on, ready, late, blocked_by`; plus milestones).
- Layout: left label column (light + id, indented under its milestone; milestone header rows show the milestone title and its planned span), right a date grid. Each task row overlays the planned bar (`░`, dim) and the actual bar (`█`, coloured like its light; running tasks extend to today and end with `▌`). A vertical today marker (`│`, highlighted) and a date ruler on top (labels every N columns depending on zoom). Rows whose dependencies are unmet show `⇠<dep>` after the label in yellow; `late` rows get a red `延期`/`late` suffix (use English `late` in code; no hard-coded Chinese).
- Zoom `+` / `-` cycles day → week → month (columns per day 3 / 1 / ¼ — i.e. month packs ~4 days per column); `←` / `→` pan by a quarter screen; `Home` jumps so today is visible. `Enter` on a row selects that task and switches back to its Overview. Rows with no dates at all are listed at the bottom ("unscheduled").
- Pure rendering function `render_gantt(data, *, width, start, zoom, today) -> list[segments]` in `tui/gantt.py` so it can be unit-tested without Textual.

## 4. Live updates (`tui/app.py`)
- With `ServerBackend`: a background worker consumes `stream()`; each `task-event` updates the matching task row (state/round/light) from a debounced re-read of `list_tasks` (at most once per 500 ms) and appends to the open page of the selected task when it is the event's task. Reconnect with backoff (1, 2, 5 s) using the last token; show `live` / `reconnecting` next to the server indicator. The 2 s full poll drops to every 15 s as a safety net while the stream is healthy.
- With `LocalBackend`: keep the 2 s poll; the open page fetches only new events (`after=next`).
- Switching backend (server appears/disappears) starts/stops the stream cleanly.

## 5. Narrow terminals (< 100 columns)
- The task list becomes a drawer: by default the main area fills the width and a one-line selector shows `◀ <light> <id> <state> ▶` (`[`/`]` move between tasks); `Tab` opens/closes the full list over the main area. The header collapses project tabs into `p` cycling with the current project name. Below 60 columns show only the selected task's Overview and the actions bar.

## 6. Tests (`tests/test_tui.py`, new `tests/test_tui_gantt.py`)
- `render_gantt`: planned-only, actual-only, overlapping planned/actual, running bar ending `▌` at today, today marker position, zoom levels, pan, milestone grouping, unmet-dependency and late markers, unscheduled rows, narrow width.
- Diff parsing into files/hunks; patch fallback (`api.task_diff` returns the approved patch when the worktree is gone; 404 when neither).
- Timeline rows and proportional bars from a synthetic event list; Log feed from `codex_event`/`build`/`test` events; Events type filter.
- `ServerBackend.stream()` against a real `make_server` on port 0: receives a newly appended event; resumes with `since` after a forced reconnect without duplicates.
- Pilot (`App.run_test`): each page renders for a fixture task; `g` toggles gantt and `Enter` jumps back to the task; live update — append an event to a task's `events.jsonl` while a server-backed app runs and assert the row/Log update without waiting for the 15 s poll; narrow size (80×30 and 50×20) shows the drawer/selector layout and `[`/`]` move selection.
- Existing tests keep passing.

## Files
create `src/orch/tui/gantt.py`, `src/orch/tui/pages.py` (and more modules under `src/orch/tui/` if useful), `tests/test_tui_gantt.py`; modify `src/orch/tui/app.py`, `src/orch/tui/data.py`, `src/orch/tui/view.py`, `src/orch/web/api.py` (patch fallback only), `tests/test_tui.py`, `tests/test_web_api.py` (patch fallback test).
