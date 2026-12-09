# M3-01: background tasks, wait, review loop

Read first: `specs/_conventions.md`, `DESIGN.md` §2 and §8, then `src/orch/pipeline.py`, `src/orch/cli.py`, `src/orch/store.py`, `src/orch/states.py`, `src/orch/prompts.py`. Do not re-read other modules unless you need a specific signature.

## Goal
Claude Code (the planner/reviewer) drives everything through `orch` commands: submit a task, wait for it in the background, review the result, request changes (the same Codex session reworks it) or pass it. `orch approve` (human-only merge) is M3-02 — do not implement it here.

## 1. Pipeline refactor (`pipeline.py`)
Split `run_task` into:
```python
def start_task(config, spec_path, store, profile: str | None = None) -> TaskRecord   # parse, resolve profile, store.create, draft → queued
def drive_task(config, record, opts: RunOptions = RunOptions()) -> TaskRecord      # continue from the current state until a stop state
def run_task(config, spec_path, store, opts=RunOptions()) -> TaskRecord             # = start_task + drive_task (keeps existing behaviour/tests)
```
`drive_task` accepts a record in state `queued` (fresh: preparing → worktree → coding, exactly as today) or `changes_requested` (rework, below). Any other state → `StoreError` naming the state. Everything currently local to the loop that must survive between invocations is read from / written to meta: `session`, `profile`, `round`, `validation_mode`, `validation_outputs`, `tokens_billable`, `worktree`/`branch`/`base_commit`/`repo`. `task_timeout_min` applies per `drive_task` invocation.

Rework from `changes_requested`:
- Reopen the worktree with `open_worktree` from meta; re-resolve the worker from meta `profile`.
- `round` = meta round + 1; the prompt is `review_prompt(comments, mode, commands)` (new in `prompts.py`): "The reviewer requested changes:\n<comments>\nAddress every point, keep the original rules, …" plus, in `agent+verify`, the validation-commands paragraph; in `orchestrator` mode the "do not build" rule. Comments are truncated with `truncate`.
- Transition `changes_requested → coding`, then the normal loop (turn, audit, build, tests, fix rounds, escalation, awaiting_review). `fix_rounds` restarts at 0 for each review cycle (document this).
- The session is resumed (same Codex session keeps the context).

Single driver guarantee: `drive_task` refuses (StoreError) if meta `pid` is set and that process is alive (psutil) and is not the current process.

## 2. Background driver (`cli.py`)
- `orch submit TASK.md [--profile NAME] [--json]`: `start_task`, then launch a detached driver process and print the task id (JSON: `{"id", "state", "pid", "log"}`); exit 0.
  - Driver command: `[sys.executable, "-m", "orch.cli", "--config", <absolute config path>, "_drive", ID]`, cwd = current dir, stdout+stderr appended to `<task dir>/driver.log`, stdin DEVNULL. On Windows use `creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW` so it survives the parent and opens no console; elsewhere `start_new_session=True`.
  - Store the driver pid in meta before returning (the driver overwrites it with its own pid anyway).
- Hidden subcommand `orch _drive ID` (not shown in help): `drive_task` on the stored record. Exceptions are already turned into `failed` by the pipeline; exit 0 if the task ended in `awaiting_review`, else 1.
- `orch run` stays the foreground variant (start + drive in-process, printing transitions).

## 3. `orch wait ID [--until STATES] [--timeout SEC] [--interval SEC] [--json]`
- `STATES`: comma-separated states, default `awaiting_review`.
- Polls meta (default interval 2 s) until the state is in STATES → exit 0; or the task reaches a **stop state** not in STATES (`awaiting_review`, `awaiting_human`, `failed`, `abandoned`, `merged`) → exit 3; or the driver pid is gone while the state is still non-stop (driver crashed) → exit 4; or timeout → exit 5.
- On exit print a one-line summary `ID: <state> (round N, profile P, billable T)` plus `reason` from the last state event if any; `--json` prints `{"id", "state", "round", "profile", "tokens_billable", "reason", "exit"}`.
- Ignores transient read errors of meta.json (it is replaced atomically, but retry a few times on JSON/OS errors before failing).

## 4. `orch review ID (--pass | --request-changes FILE) [--by NAME] [--json]`
- Only allowed in `awaiting_review` → otherwise exit 2 with a message naming the state.
- `--pass`: `awaiting_review → review_passed → awaiting_human`; append a `review` event `{by, verdict: "pass"}`.
- `--request-changes FILE`: read FILE (UTF-8, BOM tolerated; must be non-empty); copy it to `<task dir>/reviews/r<k>.md` (k = 1, 2, …); append `review` event `{by, verdict: "changes_requested", comments_path, comments_chars}`; count review cycles in meta `review_rounds`; if `review_rounds` would exceed `limits.max_review_rounds` → exit 2, state unchanged, message says so. Otherwise transition `awaiting_review → changes_requested` (field `comments_path`) and launch the detached driver exactly like `submit` (print id/pid as `submit` does).
- `--by` defaults to `claude`.
- `drive_task` reads the latest review file from meta `review_comments_path` (set by `review`).

## 5. Report
`build_report` lists review events (verdict, by, comments file) in their round sections, and shows `review_rounds`.

## 6. Tests (use the fake codex + temp repos already used by `tests/test_pipeline.py`; keep subprocess tests few and fast)
- start/drive split: `run_task` behaviour unchanged (existing tests pass).
- rework: task reaches awaiting_review; `review --request-changes` → driver resumes the same session id with a prompt containing the comments; ends in awaiting_review again; round incremented; review event + reviews/r1.md written.
- max_review_rounds enforced; review in a wrong state → exit 2.
- `review --pass` → awaiting_human.
- drive refuses while another live pid owns the task.
- `submit` launches a real detached driver (one end-to-end subprocess test with fake codex) and `wait` returns 0 at awaiting_review; `wait` exit codes 3 (stopped in failed), 4 (dead pid, non-stop state — simulate by writing meta), 5 (timeout).
- For in-process tests you may call the CLI `main([...])` with the driver launch monkeypatched to run `drive_task` synchronously.

## Files
modify `src/orch/pipeline.py`, `src/orch/prompts.py`, `src/orch/cli.py` and tests (`tests/test_pipeline.py`, `tests/test_cli.py`, `tests/test_prompts.py`, new `tests/test_review.py` if convenient).
