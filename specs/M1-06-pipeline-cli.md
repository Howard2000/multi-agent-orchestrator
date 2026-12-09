# M1-06: single-task pipeline, prompts, CLI

Read first: `specs/_conventions.md`, `DESIGN.md` §2, §3, §6, §8, and the existing modules you build on — read their code, do not re-implement them:
`config.py` (load_config, resolve_profile, escalate), `taskspec.py`, `states.py`, `events.py`, `store.py`, `codex.py` (run_turn, CodexTurn), `runner.py` (run_build, run_tests, format_issues, log_tail), `worktree.py` (create_worktree, in_place, open_worktree, snapshot, audit, diff).

M1 runs one task in the **foreground** (no daemon). It stops at `awaiting_review` (or `failed`/`abandoned`). Review/approve commands are M3 — do not add them.

## Files
- create `src/orch/prompts.py`, `src/orch/pipeline.py`
- replace `src/orch/cli.py` (keep `main(argv) -> int`), delete `tests/test_smoke.py` if superseded
- create `tests/test_prompts.py`, `tests/test_pipeline.py`, `tests/test_cli.py`

## 1. `prompts.py`

```python
def initial_prompt(spec: TaskSpec, project: Project, standing_rules: str | None) -> str
def fix_prompt(kind: str, details: str, round: int) -> str      # kind: "build" | "test"
def truncate(text: str, max_chars: int = 12000) -> str          # keep head, mark truncation
```
`initial_prompt` contains, in this order: a short role statement; fixed rules (do **not** build or compile — the orchestrator builds outside your sandbox; do not run git commit/checkout/reset/stash; do not modify paths matching <forbidden_paths>; change at most <max_changed_files> files; keep the existing file encoding; finish with a short report of files changed and why); the standing rules text if any; the task title, body, `files_hint`, `acceptance`.
`fix_prompt`: says which step failed, gives `details` (already formatted issues or log tail, truncated), and asks to fix only that and report. Prompts are English; task body is passed through verbatim (may be Chinese).

## 2. `pipeline.py`

```python
@dataclass
class RunOptions:
    profile: str | None = None          # overrides spec/routing
    abort: threading.Event | None = None

def run_task(config: Config, spec_path: Path, store: TaskStore, opts: RunOptions = RunOptions()) -> TaskRecord
```
Flow (every state change through `record.transition`, which writes the `state` event):
1. Parse spec; `project = config.project(spec.project)`; profile = `resolve_profile(config, spec.tags, opts.profile or spec.profile)`; `record = store.create(spec, profile.name)`; record `pid` (os.getpid()) in meta. draft → queued → preparing.
2. Worktree: `create_worktree(project.repo, project.worktree_root, spec.id, project.base_branch)` if `isolation == "worktree"`, else `in_place`. Store `worktree`, `branch`, `base_commit` in meta. preparing → coding.
3. Loop, `round` starting at 1 (store in meta each round):
   - `before = snapshot(wt)`; prompt = initial (round 1) or the pending fix prompt; `run_turn(config.codex, profile, prompt, cwd=wt.path, sandbox=project.sandbox, out_dir=record.dir / "rounds", round=round, resume_session=meta session or None, timeout_s=turn_timeout_min*60, on_event=..., abort=...)`.
   - on_event → `codex_event` events for kinds command / file_change / error only (not every message).
   - Save session id in meta. Append `codex` event: session, profile, model, effort, tokens_in, tokens_cached_in, tokens_out, tokens_reasoning_out, duration_s, exit, ok, timed_out, errors.
   - Turn not ok → if aborted: `abandoned`; else `error` event + `failed` (reason).
   - `after = snapshot(wt)`; `audit(...)` → `audit` event (head_moved, changed, round_changed, forbidden, too_many, violations). Violations → transition to `awaiting_review` with `reason="audit_violation"`, stop.
   - Budgets: cumulative billable tokens = Σ(tokens_in − tokens_cached_in + tokens_out) over all turns > `token_budget_per_task` → failed (reason "token_budget"). (Measured: resumed turns re-send the whole context, 78–85 % of it cached, so raw input grows fast; e.g. a 2-round task reached 1.2 M raw input but ~260 k billable.) Store the running total in meta `tokens_billable`; elapsed since start > `task_timeout_min` → failed ("task_timeout").
   - Build (if `project.build`): → building; `run_build(..., log_path=record.round_path(round, "build.log"))`; `build` event: exit, ok, timed_out, duration_s, errors (list of dicts, first 20), error_count, warning_count, new_warnings (first 20). Failure → feedback = `format_issues(errors[:20])` or `log_tail(log)` when no parsed errors; go to step "fix".
   - Tests (if any): → testing; `run_tests(...)`; one `test` event per result. Failure → feedback lists failed tests (name, exit, timed_out, crashed, forbidden_hits) + `log_tail` of the first failed log; go to "fix".
   - All passed (or no build/tests) → `awaiting_review`; stop.
   - Fix: `fix_rounds += 1`; if `fix_rounds > max_fix_rounds` → failed ("max_fix_rounds"). When `fix_rounds` is a multiple of `routing.escalate_after_fix_rounds`, call `escalate(config, profile.name)`; if it returns a name, switch to that profile, update meta `profile`, and append a `codex_event` with `kind="escalate", from=<old>, to=<new>`. Then transition → fixing, set pending prompt = `fix_prompt(kind, feedback, round)`, and start the next round.
   - State per round: round 1's Codex turn runs in `coding`; a fix round's Codex turn runs in `fixing` (no extra transition before it), followed by `fixing → building` (or `fixing → testing` when there is no build step).
4. `opts.abort` set at any point → kill current subprocess (pass the event down), → `abandoned`. KeyboardInterrupt → set abort, → `abandoned`, re-raise not needed (return record).
5. Any unexpected exception → `error` event (type, message) + `failed`, then re-raise.
6. Always at the end: write `record.dir / "report.md"` via `build_report(record)` and clear `pid` in meta.
7. Abort from another process: the pipeline polls for a file `record.dir / "ABORT"` (every ~1 s in a daemon thread) and sets the abort event when it appears.

```python
def build_report(record: TaskRecord, wt: Worktree | None = None) -> str
```
Markdown: id/title/state/profile/branch/worktree; per round: codex (model, effort, tokens, duration, ok), build (ok, error count), tests, audit violations; final Codex message of the last round (`rounds/r<N>.final.md`); `diff --stat`.

## 3. `cli.py`

Config path: `--config PATH` (global option), else env `ORCH_CONFIG`, else `./orch.yaml`. Store = `TaskStore(config.server.data_dir)`.

```
orch run <task.md> [--profile NAME]        # foreground; prints state transitions as they happen; exit 0 if awaiting_review, 1 otherwise
orch status [ID] [--json]                  # no ID: table of all tasks (id, state, profile, round, updated); ID: meta + last 10 events
orch report ID                             # print build_report
orch diff ID [--stat]                      # worktree diff vs base
orch abort ID                              # running (pid alive per psutil) → create ABORT file; not running and non-terminal → transition to abandoned
```
Errors (ConfigError, TaskSpecError, StoreError, WorktreeError) → message to stderr, exit 2. Force UTF-8 stdout (`sys.stdout.reconfigure(encoding="utf-8")`).

## 4. Tests
Use real temp git repos, the existing `tests/fake_codex.py` (extend it if needed: e.g. a mode that writes/edits a file inside `--cd`, controlled by env, and a mode sequence across calls via a counter file so turn 1 writes broken code and turn 2 fixes it), and `{python}`-based fake build/test commands. No real Codex or MSBuild.
Minimum scenarios:
- happy path: no build → awaiting_review; meta/events/report correct
- build fails on round 1, fake codex "fixes" on round 2 → build passes → awaiting_review; the round-2 prompt received by fake codex contains the parsed error; session id reused via resume
- max_fix_rounds exceeded → failed
- escalation switches profile after N fix rounds (assert `-m` model seen by fake codex)
- audit violation (fake codex edits a forbidden path, or commits) → awaiting_review with reason audit_violation
- codex turn failure → failed with error event
- abort via ABORT file during a hanging turn → abandoned, process tree killed
- test step failure feeds a fix round
- CLI: run/status/report/diff/abort with a temp config file; error exit code 2 on bad config
