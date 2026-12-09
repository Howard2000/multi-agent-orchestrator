# M5-02: shared operations layer and the L1 write API

Read first: `specs/_conventions.md`, `DESIGN.md` §7.1 (权限分级), §8, then in `src/orch/cli.py`: `_schedule_submission`, `_submitted`, the `submit`, `schedule`, `reopen` and `abort` branches of `main`, `_launch_driver`; `src/orch/pipeline.py` (`start_task`, `reopen_task` signatures and bodies), `src/orch/web/server.py` (whole file), `src/orch/server_state.py`, `src/orch/events.py` (`EVENT_TYPES`), and `tests/test_web_server.py`. Read nothing else unless you need a signature.

## Goal
CLI, the HTTP API and the coming TUI must perform task operations through **one** implementation so behaviour, validation and recorded events are identical. This task extracts the L1 operations into `orch/ops.py`, makes the CLI use it, and exposes the same operations as authenticated `POST` routes under `/api/v1`. L2 operations (approve / merge / mark-merged / clean) are **not** part of this task and must never be reachable over HTTP.

## 1. Operations layer (new `src/orch/ops.py`)
Pure functions, no printing, no `argparse`. Each takes `config`, `store`, a `launch: Callable[[TaskRecord], int]` where it may start drivers, and `by: str` (`"cli"`, `"api"`, later `"tui"`). Results are dataclasses that the CLI and API serialize. Errors are raised as the existing exception types (`TaskSpecError`, `StoreError`, `ConfigError`, ...) plus a new `OpsError(message, status)` where `status` is the HTTP status the API should use (400 bad input, 404 unknown task, 409 wrong state / conflict).

- `submit(config, store, spec_path, *, profile=None, ignore_deps=False, launch, by) -> Submitted`: today's `submit` branch (dependency check, `start_task`, `ignore_deps` flag, scheduling). `Submitted = {id, state, pid | None, waiting: bool, busy, limit, log}`.
- `schedule_now(config, store, *, launch) -> Scheduled{launched, busy, limit}`.
- `reopen(config, store, task_id, *, reason="", profile=None, launch, by) -> Submitted`: today's reopen plus an optional **profile switch** — when `profile` is given it must exist in `config.profiles`; set meta `profile` before reopening and add `profile_from`/`profile_to` to the `human` event. Then schedule like submit. (`reopen_task` gets the `by` value; `by="cli"|"api"|"tui"` all produce the `human` event; `"auto"` stays reserved for R-01.)
- `abort(config, store, task_id, *, by) -> Aborted{id, state, requested: bool}`: today's abort branch (ABORT file when a live driver exists, else `abandoned` + report). Additionally append a `human` event `{action: "abort", by}` in both paths.
- Move `_launch_driver`, `background_options` and `console_python` out of `cli.py` into a new `src/orch/launch.py` (`launch_driver`, `background_options`, `console_python`). `cli.py` keeps module-level names `_launch_driver`, `background_options`, `console_python` that refer to them, and the CLI passes `launch=lambda record: _launch_driver(config, record)` looked up at call time, so the existing tests that monkeypatch `cli._launch_driver` keep working unchanged. `web/server.py` imports from `orch.launch` (no more `from orch.cli import _launch_driver`).
- CLI `submit`, `schedule`, `reopen`, `abort` become thin wrappers: call the op with `by="cli"`, print exactly what they print today (text and `--json`), same exit codes. `orch reopen` gets `--profile NAME`.

## 2. Write API (`web/server.py`)
- `POST` is accepted only on these routes (everything else keeps returning 405 for non-GET/HEAD as today):
  - `POST /api/v1/tasks` body `{"spec": "<path to task .md>", "profile"?: str, "ignore_deps"?: bool}` → `201` + `Submitted`.
  - `POST /api/v1/tasks/<id>/abort` body `{}` → `200` + `Aborted`.
  - `POST /api/v1/tasks/<id>/reopen` body `{"reason"?: str, "profile"?: str}` → `200` + `Submitted`.
  - `POST /api/v1/schedule` body `{}` → `200` + `Scheduled`.
- Only under `/api/v1/` (not the legacy `/api/` prefix).
- Authentication: `Authorization: Bearer <token>` must equal the running server's `server.json` token (compare with `hmac.compare_digest`). Missing/invalid → `401` with `WWW-Authenticate: Bearer`. A server made by `make_server` without a token (tests, `serve` without state) rejects all writes with `401`.
- CSRF / browser hardening: require `Content-Type: application/json` (else `415`); if an `Origin` header is present it must equal the server's own origin (`http://<host>:<port>`), else `403`; keep the existing `Host` check. Body limit 64 KiB (`413`); invalid JSON or wrong field types → `400`. Unknown fields → `400`.
- Errors map from `OpsError.status`; `TaskSpecError`/`ConfigError` → `400`; unknown task → `404`; `StoreError` about state → `409`. Response body `{"error": "..."}`.
- `make_server(..., token: str | None = None)`; `run_server` passes the token it writes into `server.json`. The API's `launch` is the server's launch callable (same as the tick).
- **L2 never over HTTP**: no route for approve/merge/mark-merged/clean exists. Add a test that `POST /api/v1/tasks/<id>/approve` (and `/merge`, `/clean`) returns `404` even with a valid token, and a test that scans the routing table / handler for the substrings `approve`, `merge`, `mark_merged`, `clean` in write routes (keep it simple and robust).
- Every write op records `by="api"` in its `human` events.

## 3. Tests
- `ops`: each op directly (fake `launch`): submit (deps unmet → error; `ignore_deps`), reopen with and without profile switch (unknown profile → `OpsError` 400; event fields), abort both paths with `human` event, schedule_now.
- CLI: existing `submit`/`reopen`/`abort`/`schedule` tests pass unchanged; new `orch reopen --profile`.
- API (real server on port 0, token set): happy path for each route; 401 (missing, wrong token, server without token), 415, 403 bad Origin, 413, 400 bad JSON / unknown field, 404 unknown task, 409 wrong state (e.g. reopen of a non-failed task); `/api/` legacy prefix rejects POST; L2 routes 404.
- `human` events carry `by: "api"` for API calls and `by: "cli"` for CLI calls.

## Files
create `src/orch/ops.py`, `src/orch/launch.py`, `tests/test_ops.py`, `tests/test_web_write.py`; modify `src/orch/cli.py`, `src/orch/pipeline.py`, `src/orch/web/server.py`, and existing tests only where an import moved.
