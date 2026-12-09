# M5-01: `orch server` skeleton — single instance, headless, start/stop/status, autostart

Read first: `specs/_conventions.md`, `DESIGN.md` §7, §7.1, then `src/orch/web/server.py` (whole file), `src/orch/web/api.py` (signatures only), `src/orch/locks.py`, `src/orch/scheduler.py` (`schedule`), `src/orch/proc.py` (`process_created`, `kill_tree` signatures), `src/orch/config.py` (`ServerConfig`), and in `src/orch/cli.py` the `background_options`, `_launch_driver`, `serve` parser and `serve` branch of `main`. Read nothing else unless you need a signature.

## Goal
An optional, long-running, single-instance orchestrator server per data directory. It serves the existing read-only API/board and runs the periodic `schedule()` tick (which already includes R-01 `reconcile`). Task execution never depends on it: drivers are separate detached processes, stopping or crashing the server must not affect them, and every CLI command keeps working without it. This task is headless only; tray/TUI come later and must be able to attach via `server.json`.

## 1. State file and single instance (new `src/orch/server_state.py`)
- `<data_dir>/server.json`: `{pid, pid_created, host, port, url, token, started, version, config, schedule_interval}`. `token` = `secrets.token_urlsafe(32)` (unused by this task; reserved for M5-02 write APIs). Written atomically (temp + replace) after the HTTP socket is bound, removed on clean shutdown.
- Instance lock: hold a `FileLock(<data_dir>/server.lock)` for the server's lifetime (existing stale-pid recovery applies).
- `read_state(data_dir) -> ServerState | None`: returns the state only if the pid is alive **and** its `create_time()` matches `pid_created` (±1 s); otherwise returns None (stale file is left for the next server to overwrite; never deleted by readers).
- A second `orch server run` while one is live: print `orch server already running: <url> (pid N)` and exit 0 without binding anything.

## 2. Commands (`cli.py`)
`orch server` subcommands (all accept the global `--config`):
- `run [--headless] [--host H] [--port P] [--schedule-interval S] [--open]` — foreground. In this task `--headless` is the only mode; without it print one line `UI modes are not available yet; running headless` to stderr and continue. Defaults from `config.server` like `serve`. `--port 0` picks a free port (the real port goes into `server.json`).
- `start [same options except --open]` — launch `run --headless ...` detached with `background_options()` (from R-01; add `CREATE_BREAKAWAY_FROM_JOB` on Windows, retrying without it if `CreateProcess` fails with access denied), stdout/stderr appended to `<data_dir>/logs/server.log`. Wait up to 15 s for a live `server.json` from that pid, then print `orch server started: <url> (pid N)`; if one was already running, print the "already running" line; if it does not come up, print the last 20 log lines and exit 2.
- `stop [--timeout 10]` — if no live server: `orch server is not running`, exit 0. Otherwise create `<data_dir>/server.stop`; the server polls it every second and shuts down cleanly (HTTP server shutdown, ticker joined, `server.json` removed, lock released, stop file removed). If it is still alive after the timeout, kill **only the server pid** (never its process tree — drivers are not its children anyway, but do not walk the tree) and remove the stale stop file. Print what happened.
- `status [--json]` — live state (url, pid, uptime, started, version, config, last tick time and last tick error — see §3) or `not running` (exit 3 so scripts can test it).
- `autostart enable|disable|status` (Windows only; elsewhere print `autostart is only supported on Windows` and exit 2): manage a per-user Task Scheduler entry named `orch-server` (`schtasks /Create /SC ONLOGON /RL LIMITED /F /TN orch-server /TR "<pythonw> -m orch.cli --config <abs config> server start"`; `/Delete /F`; `/Query`). Use `pythonw.exe` next to `sys.executable` if it exists (no console flash at logon), else `sys.executable`. Quote paths for `schtasks /TR` correctly (spaces). Never require elevation; on failure print schtasks' output and exit 2.
- `orch serve` stays as a compatibility alias of `server run --headless` (same options as today, including `--open`), so existing docs and tests keep working; its help says "alias of `orch server run --headless`".

## 3. Server runtime (`web/server.py`)
- `make_server` gains `state_dir: Path | None` handling only through the caller; keep it a pure HTTP+tick factory. Put lifecycle (lock, state file, stop-file polling) in a new `run_server(config, *, host, port, schedule_interval, open_browser, launch=None)` in `web/server.py` or `server_state.py`, used by both `server run` and `serve`.
- Tick bookkeeping: record `last_tick` (ISO time), `last_tick_duration_s`, `last_tick_error` (string or None) and `launched_total` in memory; expose them.
- New read-only route `GET /api/v1/server` → `{pid, version, started, uptime_s, url, schedule_interval, last_tick, last_tick_duration_s, last_tick_error, launched_total}` (no token in the response).
- Serve every existing `/api/...` route also under `/api/v1/...` (same handlers; the board keeps using `/api/...`).
- Shutdown on stop file, Ctrl+C, or `server.shutdown()`; never touch running drivers.

## 4. Tests
No real Codex. Use `tmp_path` data dirs, `--port 0`, and short intervals.
- `server_state`: write/read round trip; dead pid → None; pid alive but `pid_created` mismatch → None; atomic write leaves no temp file.
- `run_server` in a thread: `server.json` appears with the bound port; `/api/v1/server` and `/api/v1/tasks` respond; stop file → clean shutdown, `server.json` and stop file removed, lock released.
- Second instance while the first is live → "already running", exit 0, first unaffected.
- Tick: a fake `launch` is invoked by the tick for a runnable task; a tick exception is recorded in `last_tick_error` and the server keeps running.
- CLI `server start` / `status` / `stop` end-to-end with a real subprocess (short timeouts); `status` exit 3 when not running; `stop` when not running exits 0.
- `stop` escalation: a server that ignores the stop file (monkeypatch/poll disabled) is killed after the timeout, and only its pid is killed.
- `autostart`: monkeypatch `subprocess.run` to assert the exact `schtasks` argument lists for enable/disable/status (including quoting of paths with spaces and the pythonw choice); non-Windows message.
- `orch serve` still works (existing tests unchanged).

## Files
create `src/orch/server_state.py`, `tests/test_server.py`; modify `src/orch/web/server.py`, `src/orch/cli.py`, and existing tests only if needed (`tests/test_web_server.py`, `tests/test_cli.py`).
