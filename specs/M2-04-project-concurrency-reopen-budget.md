# M2-04: project-level concurrency and test lock; budget only blocks further spending; `orch reopen`

Read first: `specs/_conventions.md`, `DESIGN.md` §2, §3, §7 (调度), then `src/orch/pipeline.py` (`drive_task`), `src/orch/scheduler.py`, `src/orch/config.py` (`Project`, `Limits`, project parsing), `src/orch/states.py`, `src/orch/runner.py` (`run_tests` signature), `src/orch/prompts.py` (signatures only), and the `review` / `abort` / `status` branches of `src/orch/cli.py`. Read nothing else unless you need a signature.

## Background (real incident, generic form)
A target program uses a machine-wide single-instance mutex. Two tasks of the same project ran in parallel; one task's program instance (orchestrator smoke test, or the worker's own run in `agent+verify` mode) held the mutex, the other's exited immediately with code 1, its smoke test was judged a crash, and an extra fix round followed. That extra round pushed the task over `token_budget_per_task`; the budget check fires right after the worker turn, **before** orchestrator validation, so the task went to `failed (token_budget)` although the round-2 code was fine — and there is no way to get it back into review.

## 1. Project-level concurrency (`config.py`, `scheduler.py`)
- `projects.<p>.max_parallel_tasks: int | None` (≥ 1; default None = only the global limit applies).
- `schedule`: a runnable record is skipped while its project already has `max_parallel_tasks` live drivers (count live drivers per project, including ones launched earlier in the same pass). Global `max_parallel_workers` still applies. Skipped records keep their FIFO position.
- `api.list_tasks`/`orch status`: no change needed beyond `waiting` already being true for such records.

## 2. Project test lock (`config.py`, new `src/orch/locks.py`, `pipeline.py`)
- `projects.<p>.exclusive_tests: bool` (default false). When true, the orchestrator holds a per-project lock while it runs the project's **tests** (not the build) in `drive_task`, and while `orch doctor` runs sandbox tests for that project.
- `locks.py`: move the pid-file lock logic out of `scheduler.SchedulerLock` into a reusable `FileLock(path, *, timeout: float | None, poll: float = 0.05, abort: threading.Event | None = None)` (None timeout = wait until acquired or `abort` set). `SchedulerLock` becomes a thin subclass/wrapper with unchanged behaviour (existing scheduler tests must pass unchanged). Lock files live in `<data_dir>/locks/<project>.tests.lock`.
- While waiting, the task stays in `testing`. After acquiring, append one event of a new type `lock` `{name, waited_s}` (add `"lock"` to `EVENT_TYPES` in `events.py`). Waiting time must not count against the test's own `timeout_sec`; it does count against `task_timeout_min` (check `expired()` / `cancelled()` while waiting by passing `abort` and polling).
- Prompts: when `validation_mode == "agent+verify"` and `exclusive_tests` is true, add one sentence to the initial/fix/review prompts telling the worker that the project's test programs must not be run concurrently with other instances and that if a test exits immediately because another instance is running it should report that instead of changing code. (Keep it short; no other prompt changes.)
- Document in the config docstring/comment: `exclusive_tests` cannot cover programs the worker starts itself inside its turn; for full serialization use `max_parallel_tasks: 1`, or `validation: orchestrator` + `exclusive_tests: true`.

## 3. Budget only blocks further spending (`pipeline.py`)
- Introduce a per-cycle budget base: meta `budget_base` = `tokens_billable` at the start of each drive (fresh submit → 0; `changes_requested` rework → current total; `reopen` → current total). The limit check uses `tokens_billable - budget_base > token_budget_per_task`. `tokens_billable` itself remains the cumulative total (stats/reporting unchanged).
- Move the budget check: after a worker turn, **always** run the audit and orchestrator validation. If validation passes → `awaiting_review` as usual even if over budget (append an `error`-free note: add field `over_budget: true` to the `awaiting_review` state event). Only when validation fails and another fix round would be needed: if over budget → `failed (token_budget)` instead of `fixing`.
- `build_report`: show `Billable tokens: <total> (this cycle: <total - budget_base> / <limit>)`.

## 4. `orch reopen ID [--reason TEXT] [--json]` (`cli.py`, `pipeline.py`, `states.py`)
For tasks that failed for reasons the reviewer judges environmental (budget, flaky environment), without losing the worktree or the worker session.
- Allowed only in `failed` whose worktree still exists and whose meta has `session` (else exit 2 with the reason). Not allowed for `abandoned`/`merged`.
- Transition `failed → queued` (already permitted) with fields `{reopened: true, reason}`; append a `human` event `{action: "reopen", by: "cli", reason, previous_reason: <last failed reason>}`; set meta `resume_mode: "verify"`, `budget_base: tokens_billable`. Then schedule like `submit` (respecting limits) and print the same submitted/waiting output.
- `drive_task` with `resume_mode == "verify"` (state `queued`): reuse the existing worktree (`open_worktree`, no re-creation, no reset), keep the session, **skip the first worker turn** and go straight to audit + orchestrator validation of the current worktree contents; then continue the normal loop (pass → `awaiting_review`; fail → fix prompt resumed in the same session, subject to `max_fix_rounds` counted from zero for this cycle and the per-cycle budget). Clear `resume_mode` once the drive starts. The verification-only pass gets the next round number (`round + 1`), has no `codex` event, and its state events carry `verify_only: true`.
- Claude may run `reopen` (it is not a merge); it is still followed by normal review and human approval.

## 5. Tests
- scheduler: two queued tasks of project P with `max_parallel_tasks: 1` and global limit 2 → only one launched; a task of another project is launched alongside; FIFO preserved.
- locks: `FileLock` acquire/release, stale takeover, wait-with-abort returns not-acquired when abort is set; `SchedulerLock` behaviour unchanged.
- pipeline (fake worker, fake tests): with `exclusive_tests`, a held lock delays the test step, a `lock` event with waited_s is recorded, the test's own timeout not consumed while waiting; abort while waiting → `abandoned`.
- budget: turn pushes total over the cycle budget but validation passes → `awaiting_review` with `over_budget: true`; validation fails while over budget → `failed (token_budget)`; rework cycle gets a fresh base.
- reopen: failed(token_budget) task with worktree+session → `reopen` → driver verifies without a `codex` event in the verify round → `awaiting_review`; verification fails → next round resumes the same session with a fix prompt; reopen refused for abandoned, missing worktree, missing session; JSON output; report shows the cycle budget line.
- prompts: sentence present only for agent+verify + exclusive_tests.

## Files
create `src/orch/locks.py`, `tests/test_locks.py`, `tests/test_reopen.py`; modify `src/orch/config.py`, `src/orch/scheduler.py`, `src/orch/pipeline.py`, `src/orch/prompts.py`, `src/orch/events.py`, `src/orch/doctor.py`, `src/orch/cli.py`, and existing tests as needed (`tests/test_scheduler.py`, `tests/test_pipeline.py`, `tests/test_config.py`, `tests/test_prompts.py`).
