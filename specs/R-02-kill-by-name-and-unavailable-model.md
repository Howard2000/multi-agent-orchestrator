# R-02: forbid kill-by-name, end turns early when the model service is unavailable

Read first: `specs/_conventions.md`, `DESIGN.md` §2 (驱动死亡与恢复), §6, then `src/orch/prompts.py`, `src/orch/workers/codex.py` (`EventParser`, `run_turn`), `src/orch/workers/__init__.py`, `src/orch/proc.py` (`run_streaming` signature and abort handling), `src/orch/pipeline.py` (`drive_task`: `on_event`, the worker turn and `turn.ok` handling), `src/orch/config.py` (`CodexConfig`, `Limits`, parsing), `src/orch/recovery.py`. Read nothing else unless you need a signature.

## Background (real incidents, generic form)
- A worker cleaned up programs it had started with a kill-by-name command for the interpreter executable. That killed the orchestrator's driver (same executable), other tasks' drivers, `orch serve` and the planner's `orch wait`. R-01 makes this recoverable; this task makes it rarer and visible.
- Twice the model service answered every request with "Selected model is at capacity" and the CLI printed `Reconnecting... 1/5 (...)` error events again and again without progressing, until the 40-minute `turn_timeout_min` expired. The task then failed as `codex_timeout`, wasting the time slot.

## 1. Prompt rule (`prompts.py`)
- Add one rule line to `initial_prompt` (in the `Rules:` list) and one sentence to `fix_prompt` and `review_prompt`:
  "Never stop processes by image/process name (e.g. `taskkill /IM`, `Stop-Process -Name`, `pkill`, `killall`); other tools, including the orchestrator itself, run under the same names. Only stop processes by the PID you started, or let the given validation commands clean up after themselves."
- Keep it identical in all three places (one module constant).

## 2. Audit trail for kill-by-name (`pipeline.py`, new helper in `src/orch/workers/codex.py` or `src/orch/audit_rules.py`)
- `kill_by_name(command: str) -> bool`: case-insensitive detection of `taskkill` with `/im` (or `-im`), `Stop-Process` with `-Name`/`-ProcessName` or fed by `Get-Process <name>` in the same pipeline, `pkill`, `killall`, and `wmic process ... delete|call terminate` with a `name=` filter. Plain `taskkill /PID n` and `Stop-Process -Id n` are **not** matches.
- In `drive_task`'s `on_event`, for `command` events that match, append an `audit` event `{round, warning: "kill_by_name", cmd}` (do not stop the turn). `build_report` lists these under a `Warnings:` line.

## 3. Unavailable model service (`workers/codex.py`, `config.py`, `pipeline.py`)
Config (`workers.<name>` for type codex, all optional):
- `unavailable_patterns: list[str]` regexes, default `["at capacity", "Reconnecting\\.\\.\\. \\d+/\\d+"]`, matched case-insensitively against error messages from `EventParser` (`error` / `turn.failed` / item `error`).
- `unavailable_after: int = 6` — end the turn when this many consecutive matching error events arrive with no progress event (`command`, `file_change`, `message`, `usage`) in between.

`limits` (optional):
- `unavailable_retries: int = 2` (≥ 0) and `unavailable_backoff_s: list[int] = [60, 300]` (the last value repeats).

Behaviour:
- `EventParser` tracks the streak; `run_turn` aborts the process when the streak reaches `unavailable_after` (reuse the `abort` mechanism of `run_streaming` with an internal event combined with the caller's abort; the caller's abort must still mean "user abort"). The returned turn has a new field `unavailable: bool` (add to `WorkerTurn`/`CodexTurn`; the experimental Claude Code worker returns `False`).
- In `drive_task`, when `turn.unavailable`:
  - append `error {reason: "worker_unavailable", message: <last matching message>, attempt}`;
  - if attempts in this round < `unavailable_retries`: sleep the backoff (interruptible by abort and checked against `task_timeout_min`), then rerun the same round's turn. If meta `session` is set, resume it with the prompt "Your previous turn was interrupted by a model service error. Continue the task from where you stopped; inspect the current changes first." Otherwise rerun the original prompt as a fresh session.
  - else transition to `failed` with `reason="worker_unavailable"`.
- Token accounting and the `codex` event are recorded for every attempt, as for normal turns, with `unavailable: true` on interrupted ones.
- A `worker_unavailable` failure is not auto-recovered by R-01 (the reviewer decides; `orch reopen` works as usual).

## 4. Tests
- prompts: the rule appears in initial/fix/review prompts.
- `kill_by_name`: positive and negative cases from the list above (including PID-based kills as negatives).
- pipeline: fake worker emitting a kill-by-name command → `audit` warning event and report line; turn continues.
- codex: a fake codex (`tests/fake_codex.py`, extend with a mode) that prints repeated `Reconnecting... 1/5 (Selected model is at capacity...)` error events and then sleeps → `run_turn` returns within a few seconds with `unavailable=True`, not `timed_out`; progress events reset the streak.
- pipeline: first attempt unavailable then success → one retry with the continue prompt on the same session, task reaches `awaiting_review`; always unavailable → `failed (worker_unavailable)` after `unavailable_retries` retries; abort during backoff → `abandoned`. Use backoff `[0]` or monkeypatch sleeping in tests.
- config: defaults, validation of negative values / invalid regex (ConfigError naming the field).

## Files
modify `src/orch/prompts.py`, `src/orch/workers/codex.py`, `src/orch/workers/__init__.py`, `src/orch/workers/claude_code.py`, `src/orch/config.py`, `src/orch/pipeline.py`, `tests/fake_codex.py`, and tests (`tests/test_prompts.py`, `tests/test_codex.py`, `tests/test_pipeline.py`, `tests/test_config.py`); you may create `src/orch/audit_rules.py` and `tests/test_audit_rules.py`.
