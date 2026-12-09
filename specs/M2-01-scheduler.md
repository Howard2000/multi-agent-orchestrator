# M2-01: bounded concurrency — queue tasks beyond `max_parallel_workers` and start them automatically

Read first: `specs/_conventions.md`, `DESIGN.md` §7 (the "调度（M2）" paragraph), then `src/orch/cli.py` (`_launch_driver`, `_submitted`, `_review`, the `submit` and `_drive` branches), `src/orch/pipeline.py` (`start_task`, `drive_task` signature only), `src/orch/store.py`, `src/orch/states.py`, `src/orch/config.py` (`Limits`). Read nothing else unless you need a signature.

## Goal
Today every `submit` (and every `review --request-changes`) launches a background driver immediately, so `limits.max_parallel_workers` is ignored. Make launches respect the limit without requiring a long-running daemon: tasks wait in `queued` / `changes_requested`, and a scheduling pass starts the next ones whenever a slot frees up.

## 1. New module `src/orch/scheduler.py`
```python
WAITING_STATES = {State.QUEUED, State.CHANGES_REQUESTED}

def driver_alive(record: TaskRecord, *, ignore_pid: int | None = None) -> bool
def active_drivers(store: TaskStore, *, ignore_pid: int | None = None) -> list[TaskRecord]
def runnable(store: TaskStore, *, ignore_pid: int | None = None) -> list[TaskRecord]
def schedule(config: Config, store: TaskStore, launch: Callable[[TaskRecord], int], *,
             ignore_pid: int | None = None) -> list[str]      # ids launched in this pass
class SchedulerLock: ...   # context manager
```
- `driver_alive`: meta `pid` set, `!= ignore_pid`, `psutil.pid_exists`, and the process looks like this task's driver: its cmdline contains `_drive` and the task id. `psutil.AccessDenied` → assume alive; `NoSuchProcess` / `ZombieProcess` → not alive. (Guards against Windows PID reuse.)
- `active_drivers`: records whose driver is alive (any state).
- `runnable`: records in `WAITING_STATES` with no live driver whose `depends_on` (from `record.spec()`; unreadable spec → skip the record) are all store records in state `merged`. Order oldest first by the timestamp of the record's **latest** `state` event into its current state (fallback: meta `updated`), ties by id.
- `schedule`: acquire `SchedulerLock(config.server.data_dir)`; if not acquired, return `[]`. Inside: `free = limits.max_parallel_workers - len(active_drivers(...))`; for the first `free` runnable records call `launch(record)` (it persists the pid); collect ids. A launch that raises → record an `error` event on that task (`message`), continue with the next. Re-read records from the store inside the lock (another process may have just launched one).
- `SchedulerLock`: file `<data_dir>/scheduler.lock` created with `os.open(..., O_CREAT | O_EXCL | O_WRONLY)` containing the owner pid. If it exists and the owner pid is dead (or unreadable and the file is older than 60 s), remove it and retry. Retry for up to 5 s (50 ms sleeps), then give up (`acquired = False`). Release deletes the file only if it still contains our pid. Must work on Windows (handle `PermissionError` on a file being deleted concurrently as "retry").

## 2. CLI integration (`src/orch/cli.py`)
- `submit`: after `start_task`, call `schedule(config, store, launch=lambda r: _launch_driver(config, r))`. If the new task was launched, output as today. Otherwise print `<id>: queued (waiting for a worker slot, <busy>/<limit> busy)`; with `--json` print `{"id", "state", "pid": null, "waiting": true, "busy", "limit"}`. Exit 0 either way.
- `review --request-changes`: same pattern after the `changes_requested` transition (replace the direct `_launch_driver` call).
- `_drive`: after the drive finishes (success, failure or exception — use `finally`), run `schedule(..., ignore_pid=os.getpid())` so a freed slot is used. Scheduling errors here must never change the finished task's state or exit code; log them to stderr.
- New command `orch schedule [--json]`: one scheduling pass; prints launched ids (or `nothing to launch`) and `busy/limit`. For recovery after crashes.
- `orch status` (list form): add a `WAITING` marker column or suffix for records in `WAITING_STATES` without a live driver, so users can tell queued-and-waiting from queued-and-starting. Keep the existing columns.
- `orch wait` is unchanged (it already polls state).

## 3. Tests (`tests/test_scheduler.py` + adjust existing CLI tests only where the new limit changes behaviour)
Use temp stores and a fake `launch` that records ids and writes a fake pid; monkeypatch `driver_alive`/psutil where needed.
- limit 2, three queued → two launched, third waits; after one driver "dies", next `schedule` launches the third.
- FIFO order by time entered into the waiting state; `changes_requested` record competes in the same order.
- dependency not merged → skipped; merged → runnable.
- `ignore_pid` excludes the calling driver from the busy count.
- PID reuse: pid alive but cmdline lacks `_drive`/id → not alive.
- launch raising → error event on that task, others still launched.
- lock: second acquirer blocks then gives up (use a short timeout parameter for tests); stale lock with dead pid is taken over; release does not delete another owner's lock.
- CLI: `submit` with the limit already reached → task stays `queued`, no driver started, message/JSON as specified; `schedule` command output; `_drive` path calls schedule with its own pid ignored (monkeypatch `schedule` and assert).

## Files
create `src/orch/scheduler.py`, `tests/test_scheduler.py`; modify `src/orch/cli.py` and existing tests only as needed. Do not modify `src/orch/config.py` (another task is editing it); `Limits.max_parallel_workers` already exists.
