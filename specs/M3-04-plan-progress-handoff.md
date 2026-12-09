# M3-04: project plan, progress view and handoff

Read first: `specs/_conventions.md`, `DESIGN.md` §5, §8 and **§12** (the design for this task), then `src/orch/taskspec.py`, `src/orch/config.py` (Project + path helper), `src/orch/store.py`, `src/orch/states.py`, `src/orch/cli.py` (submit, `_review`, `_approve`, status), `src/orch/pipeline.py` (`build_report` only — to see where per-round Codex final reports and token counts live), `src/orch/claude_setup.py` (tasks-dir default only). Read nothing else unless you need a signature.

## Goal
Give a project a durable, git-friendly progress layer so a new person or agent can pick up the work: a plan file, a derived progress view, a handoff note per approved task, and a handoff briefing. Everything here is a **read-only projection** of plan + specs + events; nothing schedules or changes task state, except the submit dependency check in §4.

## 1. Config and layout
- `Project.planning_dir: Path` — new optional key `planning_dir`, resolved like other paths (relative to the config file's directory); default: the config file's directory.
- Layout under `planning_dir` (helpers on `Project` or in the new package, your choice, one place only):
  - tasks: `<planning_dir>/tasks/<project>/`  (`*.md` task specs)
  - plan: `<planning_dir>/plans/<project>.yaml`
  - notes: `<planning_dir>/progress/<project>/<id>.md`
- `claude_setup`: the default tasks dir becomes this tasks path (CLI passes it; keep `--tasks-dir` override).

## 2. Task spec fields
`TaskSpec` gains `milestone: str | None = None` and `depends_on: list[str]` (default empty; list of id strings; validate type like `tags`). Store's synthesized frontmatter includes them. Existing specs without the fields keep working.

## 3. New package `src/orch/plan/`
`model.py`:
```python
@dataclass
class Milestone: id: str; title: str; due: date | None
@dataclass
class PlanItem: id: str; milestone: str | None; start: date | None; days: int | None; depends_on: list[str]; title: str | None
@dataclass
class Plan: project: str; milestones: list[Milestone]; items: list[PlanItem]; source: Path | None
class PlanError(Exception): ...
def load_plan(path: Path) -> Plan          # missing file -> empty Plan (source=None)
```
Validation (PlanError naming file + entry): YAML mapping; `project` matches the requested project (checked by caller or param); ids match the task-id regex; unique ids; dates ISO `YYYY-MM-DD` (yaml may already give `date`); `days` positive int; `start` and `days` both or neither; milestone references exist. Unknown keys → error (catch typos).

`progress.py`:
```python
@dataclass
class TaskProgress:
    id: str; title: str; milestone: str | None; depends_on: list[str]
    state: str               # store state, or "planned" (no record yet; spec may or may not exist)
    has_spec: bool
    planned_start: date | None; planned_end: date | None   # end = start + days (exclusive)
    actual_start: datetime | None    # ts of first state event with from == "queued"
    actual_end: datetime | None      # ts of the last transition into a terminal state, only if current state is terminal
    blocked_by: list[str]            # deps whose state != merged
    ready: bool                      # state == "planned" and not blocked_by
    late: bool                       # planned_end <= today and state != merged
@dataclass
class ProjectProgress:
    project: str; milestones: list[Milestone]; tasks: list[TaskProgress]; warnings: list[str]

def collect_progress(config, project_name: str, *, today: date | None = None) -> ProjectProgress
```
- Union of ids from: plan items, task specs in the tasks dir (parse each; unparseable spec → warning, skip), and store records whose `project` matches.
- Title: spec > record meta > plan item title > id. Milestone and depends_on: spec wins over plan; if both set and differ → warning (one per field per task). A dependency on an unknown id → warning, and it counts as blocking.
- Dependency cycle → warning listing the cycle (do not crash).
- Order: by milestone order in the plan (unassigned last), then planned_start (None last), then id.
- Read events via the existing EventLog/store APIs; tolerate malformed event lines (skip).
- `today` default `date.today()`; make it injectable for tests.

`handoff.py`:
```python
def write_task_note(config, record, *, diffstat: str) -> Path | None
def render_briefing(progress: ProjectProgress, config, *, recent: int = 5) -> str
```
- `write_task_note` (called by approve): writes `notes/<id>.md` **only if it does not already exist** (return None then). Deterministic Markdown:
  ```
  # <id>: <title>
  - milestone / state: merged / commit / merged into base: yes|no / approved: <ts>
  - rounds: <n>, fix rounds, review rounds; tokens in/out (sum of codex events); profile/model
  ## Changes        (the diffstat passed in)
  ## Review         (each reviews/r<N>.md comment file in order, verbatim, under "### Round N"; "None" if none)
  ## Worker report  (last round's Codex final report text, truncated to 4000 chars with a marker)
  ## Decisions      (planner_notes.md content if present — see §4 — else the line "_Not recorded._")
  ```
  Then append a `handoff` event `{path}` to the task.
- `render_briefing`: Markdown for a newcomer: project, plan/tasks/notes paths; milestone summary (merged/total, due, late flag); tables: in progress (non-terminal records: id, title, state, round), ready next, blocked (with blockers), late; warnings; then the `## Decisions` sections of the `recent` most recently merged tasks that have notes (by actual_end), each with its id/title. Keep it compact; no ANSI.

## 4. CLI changes
- `orch progress PROJECT [--json]`: table `ID  MILESTONE  STATE  PLANNED  ACTUAL  FLAGS` (flags: ready/blocked:<ids>/late), then warnings, then `Next: <ready ids>`. `--json`: dataclasses with ISO dates. Unknown project → 2. PlanError → 2.
- `orch handoff PROJECT [--recent N] [-o FILE]`: prints `render_briefing`, or writes it (utf-8) to FILE.
- `orch submit`: if the spec has `depends_on`, every dependency must be a store record in state `merged`; otherwise exit 2 listing the unmet ones, unless `--ignore-deps`. Nothing is created on refusal.
- `orch review ID --pass [--notes FILE]`: optional notes file (utf-8-sig, must be non-empty) copied to `<task dir>/planner_notes.md`; event field `notes_chars`. `--notes` is also accepted with `--request-changes` (same file, overwritten — latest wins).
- `_approve`: before removing the worktree, capture `diff(wt, stat=True, exclude=..., artifact_paths=...)`; after the `merged` transition and `human` event, call `write_task_note`. A failure there must **not** fail the approval: print a warning to stderr and append an `error` event; exit 0.
- Mention in `orch report` the note path when a `handoff` event exists (one line).

## 5. Tests
- plan model: valid file; each validation error; missing file → empty plan.
- taskspec: new fields parsed, defaults, type errors.
- collect_progress (temp config + store records built via TaskStore/transition, specs in a temp tasks dir, injected today): union of sources; state "planned" vs store state; actual start/end from events (including FAILED→QUEUED retry: actual_end None while not terminal); blocked/ready/late; spec-vs-plan conflict warning; unknown dependency; cycle warning; ordering; malformed spec skipped with warning.
- submit: unmet deps → 2 and no record; `--ignore-deps`; all merged → ok (fake codex as in existing CLI tests).
- review `--notes`: file copied; empty → 2.
- approve writes the note with all sections (review comments verbatim, decisions from notes, truncated worker report); existing note not overwritten; note write failure → still merged, exit 0, error event.
- handoff/progress CLI: output contains expected ids/sections; `--json` parses; `-o` writes file.

## Files
create `src/orch/plan/__init__.py`, `src/orch/plan/model.py`, `src/orch/plan/progress.py`, `src/orch/plan/handoff.py`, `tests/test_plan.py`, `tests/test_progress.py`, `tests/test_handoff.py`; modify `src/orch/config.py`, `src/orch/taskspec.py`, `src/orch/store.py`, `src/orch/cli.py`, `src/orch/claude_setup.py` (default only), and existing tests only where needed. Do not touch `src/orch/assets/`.
