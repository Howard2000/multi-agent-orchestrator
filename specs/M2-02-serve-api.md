# M2-02: `orch serve` — read-only JSON API, SSE stream, static board, scheduler tick

Read first: `specs/_conventions.md`, `DESIGN.md` §6, §7, then `src/orch/store.py`, `src/orch/events.py`, `src/orch/scheduler.py`, `src/orch/plan/progress.py` + `src/orch/plan/gantt.py` (public functions only), `src/orch/worktree.py` (`open_worktree`, `diff` signatures), `src/orch/cli.py` (`diff` branch and `_launch_driver`). Read nothing else unless you need a signature.

## Goal
A local, dependency-free web backend for the board (the page itself is M2-03): read-only JSON over task files, a Server-Sent Events stream of new events, static file serving, and a periodic scheduling pass so queued tasks start even when no driver is exiting.

## 1. Package `src/orch/web/`
`server.py`:
```python
def make_server(config: Config, *, host: str, port: int, static_dir: Path | None = None,
                schedule_interval: float = 5.0) -> ThreadingHTTPServer
def serve(config: Config, *, host: str, port: int, open_browser: bool = False) -> None
```
- Standard library only (`http.server.ThreadingHTTPServer`, `BaseHTTPRequestHandler`, `json`, `threading`). `daemon_threads = True`.
- **Security**: refuse to bind anything but a loopback address (`127.0.0.1`, `::1`, `localhost`) → `ConfigError`. Every request: `Host` header must be `127.0.0.1:<port>`, `localhost:<port>` or `[::1]:<port>`, else 403 (DNS-rebinding guard). Only `GET` and `HEAD`; other methods → 405. No CORS headers. Set `X-Content-Type-Options: nosniff`, `Cache-Control: no-store` on API responses, and a CSP `default-src 'self'; style-src 'self' 'unsafe-inline'` on HTML.
- Static: `/` → `index.html`; `/static/<path>` → files under `static_dir` (default `importlib.resources.files("orch") / "assets/web"`); reject `..`, absolute paths, backslashes; correct content types for html/js/css/svg/json; 404 otherwise. If the assets dir does not exist yet, `/` returns a minimal built-in HTML page saying the board assets are missing (so the API is usable before M2-03).
- Scheduler tick: a daemon thread calling `scheduler.schedule(config, store, launch=<cli launch function>)` every `schedule_interval` seconds (0 disables); exceptions logged to stderr, never fatal. To avoid an import cycle, `serve`/`make_server` accept a `launch` callable; the CLI passes `_launch_driver`.

`api.py` (pure functions returning JSON-able dicts, unit-testable without HTTP):
- `GET /api/config` → `{version, data_dir, projects: [names], limits: {max_parallel_workers, max_fix_rounds, max_review_rounds, token_budget_per_task}}`.
- `GET /api/tasks` → list of task summaries: `id, project, title, state, profile, round, review_rounds, tokens_billable, created, updated, driver_alive, waiting (WAITING_STATES and no live driver), alerts`. `alerts`: list of strings derived only from events/meta: `failed:<reason>` (last state event into failed), `audit` (any audit event with non-empty violations), `budget` (tokens_billable > token_budget_per_task), `stalled` (non-terminal, driver not alive, not waiting/awaiting_*), `needs_human` (state awaiting_human). Sorted by `updated` desc.
- `GET /api/tasks/<id>` → `{meta, report: <report.md text or null>, rounds: [file names under rounds/], reviews: [file names under reviews/], has_worktree}`. Unknown id → 404 JSON `{error}`. Ids validated with the task-id regex (else 400).
- `GET /api/tasks/<id>/events?after=<n>&types=a,b` → `{events: [...], next: <line count>}`; `after` = number of lines already seen (default 0); malformed lines skipped but counted.
- `GET /api/tasks/<id>/files/<rounds|reviews>/<name>` → text/plain (utf-8, errors replace), name must match `^[A-Za-z0-9._-]+$`; cap 2 MB (truncate with a marker).
- `GET /api/tasks/<id>/diff?stat=1` → text/plain diff via the same code path as `orch diff` (exclude validation outputs and artifact paths); no worktree → 404.
- `GET /api/agents` → for each live driver: `{task, state, pid, started (process create time ISO), elapsed_s, cpu_percent, rss_mb, children: [{pid, name, rss_mb}]}` via psutil (children recursive; AccessDenied tolerated).
- `GET /api/projects/<name>/progress` → `collect_progress` as JSON (ISO dates); `GET /api/projects/<name>/gantt` → `gantt.to_json` output. Unknown project → 404; `PlanError` → 422 `{error}`.

`sse.py`:
- `GET /api/stream?since=<token>`: `text/event-stream`. On connect, if `since` is given it is an opaque token from a previous `ready`/`event` message (`<task>:<line>` pairs encoded compactly, e.g. JSON then base64url); otherwise start at the current end of every events file (no backlog). Poll every 0.5 s: for each task dir, read new complete lines from `events.jsonl` (track byte offsets; ignore a trailing partial line until it completes), emit `event: task-event` with `data: {"task": id, "line": n, "event": {...}}` and an `id:` equal to the updated token. New task dirs are picked up automatically (from line 0). Emit `event: heartbeat` every 15 s. First message: `event: ready` with the token. Client disconnect (BrokenPipe/ConnectionReset) ends the thread quietly.

## 2. CLI
`orch serve [--host 127.0.0.1] [--port <server.port>] [--open] [--no-schedule]` — prints the URL, serves until Ctrl+C (clean shutdown, exit 0). `--open` opens the default browser. Uses `config.server.host/port` as defaults; non-loopback → exit 2.

## 3. Tests (`tests/test_web_api.py`, `tests/test_web_server.py`)
- api functions over a temp store with records/events/rounds created via the store APIs: summaries and each alert kind; task detail; events paging with `after` and `types`; malformed line counted; file endpoint name validation and truncation; progress/gantt JSON; unknown project/id.
- server on port 0 in a thread (`make_server(..., schedule_interval=0)`): `GET /api/tasks` 200 JSON; bad Host → 403; POST → 405; path traversal in `/static/../` → 404; missing assets → built-in page; HTML has the CSP header.
- SSE: connect with `http.client`, read `ready`, append an event to a task's events.jsonl, receive the `task-event` within 3 s; partial trailing line not emitted until completed; reconnect with `since` token resumes without duplicates; new task dir picked up.
- scheduler tick: `make_server(..., schedule_interval=0.05, launch=fake)` launches a queued task (fake records the call).
- CLI: non-loopback host → 2.

## Files
create `src/orch/web/__init__.py`, `src/orch/web/server.py`, `src/orch/web/api.py`, `src/orch/web/sse.py`, `tests/test_web_api.py`, `tests/test_web_server.py`; modify `src/orch/cli.py`. Do not create `src/orch/assets/web/` (M2-03 does). No new dependencies.
