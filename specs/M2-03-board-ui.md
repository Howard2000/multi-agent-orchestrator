# M2-03: board single-page UI (no build, no third-party libraries)

Read first: `specs/_conventions.md`, `DESIGN.md` §6, §7 and §12, then `src/orch/web/api.py` and `src/orch/web/server.py` (routes and JSON shapes only), `src/orch/plan/gantt.py` (`to_json` shape). Read nothing else unless you need a signature.

## Goal
The page served by `orch serve` at `/`: a read-only live board for tasks, agents and project gantt charts. Plain HTML/CSS/ES2020 JavaScript, no frameworks, no CDN, no inline scripts (the server's CSP is `default-src 'self'; style-src 'self' 'unsafe-inline'`), works offline. UI text in Chinese.

## Files
`src/orch/assets/web/index.html`, `src/orch/assets/web/app.js`, `src/orch/assets/web/style.css` (one JS file is fine; keep it organised in sections, ~1500 lines max).

## Global
- Hash routing: `#/board` (default), `#/task/<id>`, `#/agents`, `#/gantt/<project>`.
- Top bar: title "orch", nav tabs (看板 / Agent 池 / 甘特), project filter (from `/api/config`, "全部" default; persisted in `localStorage` inside try/catch), alert chips with counts (failed / audit / budget / stalled / needs_human; click → board filtered to that alert), SSE connection dot (green connected, grey reconnecting).
- Live updates: one `EventSource('/api/stream')`; on disconnect reconnect with backoff (1, 2, 5, 10 s) passing the last token as `since`. A `task-event` of type `state` (or any type for the open task) triggers a debounced (300 ms) refresh of the affected view; also refresh the board every 15 s as a fallback.
- Security: render all data with `textContent` / `createElement`; never assign data to `innerHTML`; no `eval`, no inline event attributes.
- Light and dark themes via CSS custom properties and `prefers-color-scheme`. Responsive down to 360 px (columns wrap / scroll horizontally inside the board only).
- Time display: local time `MM-DD HH:mm`; durations like `3m12s`, `1h05m`.

## Views
1. **看板** — columns: 排队 (`queued`, `changes_requested` — mark "等待槽位" when `waiting`), 进行中 (`preparing`, `coding`, `building`, `testing`, `fixing`, `auto_review`), 待审查 (`awaiting_review`), 待人工 (`review_passed`, `awaiting_human`), 已合入 (`merged`), 失败/放弃 (`failed`, `abandoned`). Each column shows a count. Card: id, title (2-line clamp), project, profile, round (+ review rounds), billable tokens (k), age since `updated`, alert badges, status dot (green running with live driver, amber waiting, red failed/stalled, grey otherwise). Click → task detail.
2. **任务详情** (`#/task/<id>`): header with id/title/state/project/profile/round/tokens/branch/worktree and a back link.
   - **时间线** (inline SVG, width = container): x axis = time from first to last event (min span 1 min) with ticks; lanes: 状态 (one coloured segment per state from its `state` event to the next), Codex (blocks per `codex` event: `[ts - duration_s, ts]`), 编译 (`build` events, red if exit≠0), 测试 (`test` events, red if failed), 审查 (markers for `review` events), 错误 (markers for `error`/`audit` with violations). Each element has an SVG `<title>` tooltip with details. Legend below.
   - **最近编译错误**: table (file, line, code, msg) from the last `build` event's `errors`.
   - **Diff**: button "加载 diff" → `GET /api/tasks/<id>/diff` (and `?stat=1` summary first); render in a `<pre>` with per-line classes for `+`, `-`, `@@`, file headers; 404 → "无 worktree".
   - **实时事件**: list of events (time, round, type, one-line summary; `codex_event` shows kind + cmd), newest at bottom, auto-scroll unless the user scrolled up; initial load via `/api/tasks/<id>/events`, then appended from SSE for this task; cap 2000 rows in the DOM.
   - **轮次文件 / 审查意见**: lists from the detail endpoint; click opens the text in a viewer panel (`/api/tasks/<id>/files/...`).
   - **审计**: last `audit` event: changed files count, head moved, violations list.
   - **报告**: `report` text in a collapsible `<pre>`.
3. **Agent 池** — table from `/api/agents`, refreshed every 3 s while visible: task (link), state, pid, elapsed, CPU %, RSS MB, children (name/pid/RSS, collapsible). Empty state: "当前没有运行中的 driver".
4. **甘特** (`#/gantt/<project>`; project select when none chosen) — data from `/api/projects/<p>/gantt`:
   - Inline SVG; one row per task grouped by milestone sections (section header rows; "未分配" last); day columns with a date header (week boundaries emphasised, weekends shaded), horizontal scroll inside the chart container if wider than the viewport.
   - Planned bar: outlined; actual bar: filled, inset below the planned bar, colour by state (merged green, running blue, failed red, waiting amber, planned none). Late tasks get a red outline. Milestone `due` → diamond on its section row. Today → vertical dashed line.
   - Dependencies: thin connector from the dependency's bar end to the dependent's bar start (use actual bar if present else planned; skip if either has no bar).
   - Row label: id + title (truncate with tooltip). Click a row → task detail when the task has a store record (state ≠ `planned`).
   - Footer: warnings from `/api/projects/<p>/progress` and links "下载 CSV (generic/jira)" are **not** included (no download endpoints) — instead show the CLI command text `orch gantt <p> --format csv --dialect jira -o <file>` for copying.

## Tests (`tests/test_web_assets.py`; no browser available)
- The three files exist and load via `importlib.resources.files("orch") / "assets/web"`; served by `make_server` at `/`, `/static/app.js`, `/static/style.css` with correct content types.
- `index.html` references `/static/app.js` and `/static/style.css`; contains no inline `<script>` body, no `on*=` attributes, no `http://` / `https://` URLs anywhere in the three files (offline + CSP).
- `app.js` contains no `innerHTML =`, `eval(`, `new Function`.
- Every `/api/...` path literal used in `app.js` (scan with a regex, normalising `${...}` segments) matches a route the server actually handles (request it against a temp store and expect not-404 for the static part, or build the route list from `server.py` if it exposes one).
- If `node` is on PATH, `node --check app.js` succeeds (skip otherwise).

## Files
create `src/orch/assets/web/index.html`, `src/orch/assets/web/app.js`, `src/orch/assets/web/style.css`, `tests/test_web_assets.py`. Modify `src/orch/web/server.py` only if a route list needs exposing for the test. No new dependencies.
