# R-03: zero-token sandbox preflight; reopen without a session

Read first: `specs/_conventions.md`, `DESIGN.md` §0, §2 (驱动死亡与恢复), §3, then `src/orch/doctor.py`, `src/orch/workers/codex.py` (`sandbox_exec`, `EventParser`), `src/orch/workers/__init__.py`, `src/orch/pipeline.py` (`drive_task`, `reopen_task`), `src/orch/recovery.py`, `src/orch/prompts.py`, `src/orch/config.py` (`CodexConfig`, parsing). Read nothing else unless you need a signature.

## Background (real incident, generic form)
Two Codex installations on one machine (a desktop app and the CLI used by the orchestrator) share the same OS sandbox user accounts but store their sandbox credentials separately (each under its own `CODEX_HOME`). An update of one installation re-ran sandbox setup, which reset the sandbox users' passwords and wrote the new credentials only to its own home. The next orchestrated turn failed with "sandbox users missing or incompatible", the CLI tried to re-run setup itself, which needs elevation and failed non-interactively ("setup helper exited with status 1"). Every sandboxed command in the turn failed; nothing told the user what was wrong.

A zero-token probe detects this in about 3 seconds: `<wrapper> sandbox -c sandbox_mode=<mode> -- whoami` exits 0 and prints the sandbox account when the sandbox works.

## 1. Preflight (`pipeline.py`, `config.py`)
- Config `workers.<name>.sandbox_preflight: bool = true` and `workers.<name>.sandbox_preflight_cmd: list[str] = ["whoami"]` (codex type only), plus `workers.<name>.sandbox_repair_hint: str | None` (free text shown on failure; default None → built-in generic hint below).
- In `drive_task`, after the worktree is ready and before the first worker turn of the drive (also before a verify-only pass), when `worker.supports_sandbox_exec()`, `sandbox_preflight` is true and `project.sandbox != "danger-full-access"`: run `worker.sandbox_exec(sandbox_preflight_cmd, cwd=wt.path, sandbox=project.sandbox, env=worker_env, timeout_s=60, log_path=record.dir / "rounds" / f"r{round}.sandbox-preflight.txt", abort=abort)`.
- Pass = exit 0 and not timed out. Either way append an `audit` event `{round, check: "sandbox_preflight", ok, duration_s}`.
- Failure: append `error {reason: "sandbox_unavailable", message: <last 20 lines of the log>, hint}` and transition to `failed` with `reason="sandbox_unavailable"`. No worker turn is started, no tokens are spent. Not auto-recovered by R-01 (needs the user).
- Built-in hint (English, generic): "The worker sandbox is not usable for this worker's home directory. If another installation of the worker re-ran sandbox setup, the shared sandbox accounts' credentials changed: re-run sandbox setup for this installation from an elevated terminal (or sync its sandbox credentials), check with `orch doctor <project>`, then `orch reopen <task>`."

## 2. In-turn detection (`workers/codex.py`, `pipeline.py`)
- Config `workers.<name>.sandbox_error_patterns: list[str]` regexes, default `["sandbox users missing or incompatible", "setup helper exited with status"]`, matched case-insensitively against error messages and against stderr lines of the turn.
- When one matches during a turn, abort the turn (same internal-abort mechanism as R-02's unavailable detection; the caller's abort still means user abort). The turn gets `sandbox_broken: bool = True` (add to `WorkerTurn`/`CodexTurn`; Claude Code worker returns `False`).
- `drive_task`: `turn.sandbox_broken` → record the `codex` event as usual, then the same `error`/`failed (sandbox_unavailable)` handling as the preflight (message = matching line).

## 3. Doctor (`doctor.py`)
- Add a first `sandbox` check running the same preflight command in the project repo (or worktree check dir); on failure the hint is part of the check detail and all sandbox-dependent checks are skipped with "sandbox unavailable".

## 4. Reopen without a session (`pipeline.py`)
A task can fail before the worker produced a session (preflight failure, or a driver killed before the session event). Today `reopen_task` refuses it.
- `reopen_task`: if the worktree exists but meta `session` is empty, set `resume_mode: "restart"` instead of `"verify"` (all other behaviour unchanged).
- `drive_task` with `resume_mode == "restart"` (state `queued`): reuse the existing worktree like verify mode, then run a normal first worker turn with `initial_prompt` as a new session, prefixed with: "The worktree may already contain partial changes from an interrupted attempt. Inspect them (git status / git diff) before continuing." State events carry `restart: true`.
- R-01 auto-recovery: use this path too when the session is missing (replace the "no session → stay failed" rule in `recovery.py`).

## 5. Tests
- Fake worker with a configurable `sandbox_exec` result: preflight pass → normal run with an `audit` preflight event; preflight fail → `failed (sandbox_unavailable)` with hint, no worker turn invoked, zero tokens; `sandbox_preflight: false` skips it; `danger-full-access` skips it; custom `sandbox_repair_hint` used.
- codex: fake codex printing a matching error event → turn returns quickly with `sandbox_broken=True`; matching stderr line also detected.
- doctor: failing sandbox check skips the dependent checks with the hint in the detail.
- reopen: failed task without session → `resume_mode: "restart"`, driver runs the initial prompt with the prefix as a new session in the existing worktree; R-01 auto-recovery restarts a task whose session is missing.
- config defaults and invalid regex → ConfigError naming the field.

## Files
modify `src/orch/pipeline.py`, `src/orch/config.py`, `src/orch/doctor.py`, `src/orch/workers/codex.py`, `src/orch/workers/__init__.py`, `src/orch/workers/claude_code.py`, `src/orch/recovery.py`, `src/orch/prompts.py`, `tests/fake_codex.py`, and tests (`tests/test_pipeline.py`, `tests/test_codex.py`, `tests/test_doctor.py`, `tests/test_reopen.py`, `tests/test_recovery.py`, `tests/test_config.py`).
