# R-01: detect dead drivers, clean up their workers, recover once automatically

Read first: `specs/_conventions.md`, `DESIGN.md` §2, §6, §7 (调度/预算与恢复), then `src/orch/scheduler.py`, `src/orch/proc.py`, `src/orch/pipeline.py` (`drive_task`, `reopen_task`), `src/orch/store.py`, `src/orch/states.py`, `src/orch/events.py`, `src/orch/config.py` (`Limits`), `src/orch/workers/__init__.py`, `src/orch/workers/codex.py`, `src/orch/runner.py` (only the `run_streaming` call sites), and the `_launch_driver`, `_wait`, `_drive`, `status` parts of `src/orch/cli.py`. Read nothing else unless you need a signature.

## Background (real incidents, generic form)
- A worker, while cleaning up programs it had started, ran a kill-by-name command for the interpreter executable. That also killed the orchestrator's background driver for the task (the driver is the same executable). The task stayed in `coding` forever: nothing notices a dead driver, `orch wait` only exits with code 4 and leaves the state unchanged.
- The worker session id is persisted only after a worker turn returns (`record.update(session=...)` after `run_turn`). When the driver dies mid-turn the session id is lost, so `orch reopen` refuses the task ("worker session is missing") and the user had to patch `meta.json` by hand.
- When the driver dies, processes it started (the worker and its descendants, or a build/test command) may keep running and keep writing to the worktree.

## 1. Process identity (`scheduler.py`, `cli.py`, `pipeline.py`)
- Whenever meta `pid` is written for a driver, also write `pid_created` (`psutil.Process(pid).create_time()`, float; None if unavailable). This includes `_launch_driver`, the venv-redirector ownership transfer in `_drive`, and the `record.update(pid=os.getpid(), ...)` in `drive_task`.
- `driver_alive`: if `pid_created` is recorded and differs from the live process's `create_time()` by more than 1 s, the driver is dead (PID reused). Keep the existing cmdline check and `AccessDenied → alive` behaviour.

## 2. Persist the session early (`pipeline.py`)
- In `drive_task`'s `on_event`, when an event of kind `session` arrives with a session id different from meta `session`, `record.update(session=...)` immediately. (The parser already emits `{"kind": "session", ...}` for `thread.started`.) The post-turn update stays.

## 3. Track child processes (`proc.py`, `workers/*`, `runner.py`, `pipeline.py`)
- `run_streaming(..., on_spawn: Callable[[int], None] | None = None)`: called once in the calling thread right after `Popen` succeeds, with the child pid.
- Thread an optional `on_spawn` through `Worker.run_turn` (protocol + Codex + experimental Claude Code worker) and the runner's build/test entry points that call `run_streaming`, and through `sandbox_exec`.
- `drive_task` passes an `on_spawn` that records meta `children: [{pid, created, role}]` (`role` = `"worker"`, `"build"`, or the test name) and removes the entry after that call returns (in a `finally`). Meta `children` is `[]` when nothing runs. Writes happen from the driver's main thread only.

## 4. `reconcile` (new `src/orch/recovery.py`)
`reconcile(config: Config, store: TaskStore, *, ignore_pid: int | None = None) -> list[str]` returns the ids it changed.
- Running states: `preparing, coding, building, testing, fixing, auto_review`. For every record in a running state whose driver is not alive (`driver_alive(record, ignore_pid=ignore_pid)` false) and whose `driver.launch` handoff file does not exist:
  1. Kill every recorded child whose pid still exists **and** whose `create_time()` matches `created` (within 1 s), using `proc.kill_tree`. Never kill a pid whose identity does not match.
  2. Re-load the record and re-check (state still running, driver still dead) before changing anything.
  3. Append an `error` event `{reason: "driver_died", pid, state: <state it was in>, killed: [pids]}`, transition to `failed` with `reason="driver_died"`, `record.update(pid=None, pid_created=None, children=[])`.
  4. Auto-recovery (§5).
- Must be safe to call concurrently from several processes: callers hold the scheduler lock (see §6); `reconcile` itself does not take it.

## 5. One automatic recovery per cycle (`config.py`, `pipeline.py`, `recovery.py`)
- New `limits.auto_recover_driver: int = 1` (≥ 0; 0 disables).
- Meta `driver_recoveries` counts automatic recoveries in the current cycle. Reset to 0 wherever `budget_base` is reset for a new cycle (fresh submit, `changes_requested` rework, human `orch reopen`) — but **not** by an automatic reopen.
- After step 3, if `driver_recoveries < auto_recover_driver`, the worktree directory exists and meta `session` is set: increment `driver_recoveries` and call `reopen_task(record, reason="driver_died", by="auto")`. Otherwise leave the task in `failed`.
- `reopen_task(record, reason="", by="cli")`: new `by` parameter. With `by="auto"` it writes a `recovery` event `{action: "auto_reopen", reason, previous_reason, attempt: <driver_recoveries>}` instead of the `human` event, adds `auto: true` to the `failed → queued` state event, and does not reset `driver_recoveries`. Behaviour for `by="cli"` is unchanged apart from resetting `driver_recoveries` to 0.
- Add `"recovery"` to `EVENT_TYPES`.

## 6. Where reconcile runs (`scheduler.py`, `cli.py`)
- `schedule()` calls `reconcile(config, store, ignore_pid=ignore_pid)` first, inside the existing scheduler lock, before counting active drivers. This covers driver exit, `submit`, `reopen`, `orch schedule` and the `orch serve` tick, and lets an auto-reopened task be launched in the same pass.
- `orch wait`:
  - State in `WAITING_STATES` (`queued`, `changes_requested`) with no live driver: this is "waiting for a slot", not "driver gone". Call `schedule(...)` and keep polling. (Currently this returns exit 4 immediately.)
  - State running with no live driver: call `schedule(...)` (which reconciles), re-load, and continue the loop — the task is now either `failed` (stop state → exit 3 as today) or `queued` and possibly relaunched (keep waiting).
  - Exit 4 remains only for a state that is neither waiting, running, nor a stop state and has no driver (e.g. `review_passed` stuck) — keep the existing message.
  - Scheduling failures inside `wait` (lock timeout) are printed to stderr and the loop continues.
- `orch status` (list form) stays read-only: in the last column print `DEAD` for a running-state record whose driver is not alive (precedence: `CLEANUP`, `WAITING`, `DEAD`, `-`). `status --json` unchanged.
- Web API `list_tasks`: add `driver_dead: bool` (running state and not alive); no UI change required.

## 7. Report
- `build_report` (or wherever the task report lists failures): when the task has `recovery` events, add a line `Automatic recoveries: N (last: <reason>)`.

## 8. Tests
Use real short-lived helper processes (`sys.executable -c ...`) for liveness and kill tests; no Codex.
- `driver_alive`: recorded `pid_created` mismatch → dead; matching → alive (current process with a fake `_drive` cmdline can be simulated by monkeypatching `psutil.Process.cmdline`).
- Early session: fake worker emits a session event then fails/aborts → meta `session` is set.
- `on_spawn`: `run_streaming` calls it with the child pid; `drive_task` records and clears `children` around a fake worker turn and around build/test.
- `reconcile`: task in `coding` with a dead pid and a live recorded child (a sleeping helper) → child killed, `error` + `state` events, `failed (driver_died)`, then auto-reopened to `queued` with a `recovery` event and `auto: true`; a recorded child whose `created` does not match is **not** killed; second death in the same cycle stays `failed`; no session → stays `failed`; `auto_recover_driver: 0` → stays `failed`; live driver or existing `driver.launch` → untouched; human `reopen` resets `driver_recoveries`.
- `schedule`: a dead running task is reconciled and its auto-reopened record launched in the same pass (fake `launch`).
- `wait`: queued task without driver no longer exits 4 (use a short `--timeout` → exit 5, and verify `schedule` was invoked); running task whose driver is dead ends in exit 3 when recovery is disabled.
- `status`: `DEAD` column.
- `EVENT_TYPES` includes `recovery` (existing parametrized test covers it).

## Files
create `src/orch/recovery.py`, `tests/test_recovery.py`; modify `src/orch/scheduler.py`, `src/orch/proc.py`, `src/orch/pipeline.py`, `src/orch/runner.py`, `src/orch/workers/__init__.py`, `src/orch/workers/codex.py`, `src/orch/workers/claude_code.py`, `src/orch/config.py`, `src/orch/events.py`, `src/orch/cli.py`, `src/orch/web/api.py`, and existing tests as needed (`tests/test_scheduler.py`, `tests/test_pipeline.py`, `tests/test_reopen.py`, `tests/test_cli.py`, `tests/test_config.py`, `tests/test_codex.py`, `tests/test_web_api.py`).
