# M3-05: gantt export (mermaid, csv generic/jira, json) and csv plan import

Read first: `specs/_conventions.md`, `DESIGN.md` §12, then `src/orch/plan/model.py`, `src/orch/plan/progress.py`, `src/orch/config.py` (Project path properties only), and the `progress`/`handoff` branches of `src/orch/cli.py`. Read nothing else unless you need a signature.

## Goal
Project the progress data from M3-04 into formats people already use: a mermaid gantt that GitHub renders, a CSV for Excel/Feishu ("generic") and for the Jira CSV importer ("jira"), and JSON for the future dashboard. Also import a generic CSV back into the plan. All of this is a read-only projection of `collect_progress`, except `plan import`, which only writes the plan file and missing draft specs.

## Date conventions (apply everywhere)
- Internally `planned_end` is **exclusive** (`start + days`). In every human-facing output (mermaid uses duration, see below; CSV columns) the end/due date is **inclusive**: `planned_end - 1 day`. Import converts back: `days = (end - start).days + 1`; `end < start` → error.
- Actual bar: `actual_start.date()` → `actual_end.date()` (inclusive) if ended, else today (injectable) for non-terminal started tasks. Not started → no actual bar.

## 1. `src/orch/plan/gantt.py`
```python
@dataclass
class GanttRow:
    id: str; title: str; milestone: str | None; state: str
    planned_start: date | None; planned_end: date | None      # inclusive
    actual_start: date | None; actual_end: date | None        # inclusive; open bars end today
    depends_on: list[str]; ready: bool; late: bool; blocked_by: list[str]

def gantt_rows(progress: ProjectProgress, *, today: date | None = None) -> list[GanttRow]
def to_json(progress, rows) -> str          # {"project", "milestones": [{id,title,due}], "rows": [...]}, ISO dates
def to_mermaid(progress, rows) -> str
def to_csv(progress, rows, dialect: str) -> str     # "generic" | "jira"
```
`to_mermaid`:
```
gantt
    title <project>
    dateFormat YYYY-MM-DD
    axisFormat %m-%d
    section <milestone title>          (plan order; then "Unassigned" if any)
    <milestone title> due :milestone, m_<sid>, <due>, 0d     (only if due)
    <id> <title> :<tags>p_<sid>, <start>, <days>d            (planned bar, if planned)
    <id> actual :<tags>a_<sid>, <start>, <days>d             (actual bar, if started)
```
- `<sid>`: id with every char outside `[A-Za-z0-9_]` replaced by `_`, uniqueness guaranteed (append `_2`, … on collision).
- Tags (comma-separated, followed by `, ` when present): `done` if state merged; `active` if non-terminal and started; `crit` if late. Put tags on both bars of that task.
- Sanitise titles: replace `:`, `;`, `#` and newlines with spaces; collapse whitespace; truncate to 60 chars.
- Tasks with neither bar: listed in a trailing comment `%% unscheduled: <ids>`.
- Durations in mermaid: `<days>d` where days = inclusive span length (≥1).

`to_csv` (use the `csv` module, `\r\n` line endings, the returned text is written with a UTF-8 BOM by the CLI):
- generic columns: `id,title,milestone,start,end,depends_on,state,actual_start,actual_end,flags` — `depends_on` joined with `;`; `flags` like progress (`ready`, `blocked:<ids>`, `late`, space-separated); empty cells for None.
- jira columns: `Issue Id,Summary,Issue Type,Status,Start date,Due date,Parent Id,Labels,Description` followed by N columns all named `Inward issue link (Blocks)` (N = max dependency count, at least 0). Rows: one `Epic` per plan milestone (Issue Id 1..M, Summary = title, Due date = milestone due), then one `Task` per row (Issue Id M+1…; Parent Id = its milestone's Issue Id; Labels = `orch` and the task id with spaces removed, space-separated; Description = `orch task <id>`). Status: merged → `Done`; planned → `To Do`; failed/abandoned → `Done` too but add label `orch-<state>`; otherwise `In Progress`. Inward Blocks links hold the Issue Ids of dependencies (dependencies not in the export are omitted). Dates `yyyy-MM-dd`.

## 2. `src/orch/plan/model.py`: `dump_plan(plan: Plan) -> str`
YAML with keys `project, milestones, tasks` in that order; per entry keep the field order of the dataclasses; omit None fields and empty `depends_on`; dates as `YYYY-MM-DD` strings; `allow_unicode=True`, `sort_keys=False`. `load_plan(dump_plan(p))` must equal `p` (except `source`).

## 3. `src/orch/plan/importer.py`
```python
@dataclass
class ImportResult:
    plan_path: Path; added: list[str]; updated: list[str]; milestones_added: list[str]
    drafts: list[Path]; warnings: list[str]

def import_csv(config, project: str, csv_path: Path, *, dry_run: bool = False) -> ImportResult
```
- Read utf-8-sig. Required columns `id`; optional `title,milestone,start,end,depends_on`; all other columns ignored (so a generic export re-imports). Unknown/blank `id` rows → PlanError naming the CSV line.
- Per row: `start`/`end` both or neither (ISO dates); `depends_on` split on `;`, `,` or whitespace. Validate ids with the task-id regex.
- Merge into the existing plan (`load_plan`): rows update existing items by id (only the columns present and non-empty in that row; empty cell = keep existing value) or append new items in CSV order. A `milestone` value not in the plan creates a milestone `{id: value, title: value}` (record in `milestones_added`).
- Validate the merged plan by round-tripping through `dump_plan` + `load_plan` before writing (so the same validation rules apply); write the plan file (create `plans/` dir), utf-8 no BOM. If the existing file had YAML comments (any line whose stripped form starts with `#`), add a warning that comments are not preserved.
- Draft specs: for each imported id with no spec file `tasks/<project>/<id>.md` and no store record, write a skeleton (never overwrite): frontmatter `id, project, title (row title or id), tags: [], milestone, depends_on` (omit empty), then body `## 背景\n\nTODO\n\n## 要改什么\n\nTODO\n\n## 不要动什么\n\nTODO\n\n## 验收标准\n\nTODO\n`. The skeleton must parse with `parse_task`.
- `dry_run`: compute everything, write nothing.

## 4. CLI
- `orch gantt PROJECT --format mermaid|csv|json [--dialect generic|jira] [-o FILE] [--write]`
  - default stdout; `-o FILE` writes the file (csv with UTF-8 BOM, others without).
  - `--write` (mermaid only; error otherwise): update `<planning_dir>/plans/<project>.md` — replace the block between `<!-- orch:gantt:begin -->` and `<!-- orch:gantt:end -->` with a fenced ```` ```mermaid ```` block; if the file or markers are missing, create the file with `# <project> plan` + markers + block (or append markers + block to an existing file). Print the path.
  - `--dialect` only with csv. For jira, print to stderr a one-line hint: set the date format to `yyyy-MM-dd` in the Jira importer and map `Inward issue link (Blocks)` to the Blocks link.
- `orch plan import FILE --project PROJECT [--dry-run]`: prints added/updated ids, milestones added, drafts created, warnings. (Use a `plan` subparser group with `import` as its only subcommand for now.)
- Errors (PlanError, bad args) → exit 2.

## 5. Tests (`tests/test_gantt.py`, `tests/test_plan_import.py`; fixed `today`)
- gantt_rows: inclusive end conversion; open actual bar ends today; not-started task has no actual bar.
- mermaid: golden-string test for a small project (2 milestones, unassigned task, merged/active/late/planned tasks, a title with `:` and `#`, an id with `.`/`-`, colliding sanitised ids); unscheduled comment.
- csv generic: header + rows parse back with `csv`; `;`-joined deps; flags.
- csv jira: epics first with ids 1..M; Parent Id mapping; status mapping incl. failed label; repeated Blocks columns with correct Issue Ids; missing dependency omitted.
- json parses; dates ISO.
- dump_plan round-trip.
- import: new plan from CSV; update keeps unspecified fields; empty cells keep values; new milestone created; generic export → import into an empty plan reproduces the same items (round trip); end < start error with line number; drafts created only where missing and parse; existing spec untouched; dry run writes nothing; comment warning.
- CLI: `gantt --write` creates file, then replaces only the marked block on re-run (surrounding text preserved); `--dialect` with mermaid → 2; `-o` csv starts with BOM; `plan import` output.

## Files
create `src/orch/plan/gantt.py`, `src/orch/plan/importer.py`, `tests/test_gantt.py`, `tests/test_plan_import.py`; modify `src/orch/plan/model.py` (add `dump_plan`), `src/orch/cli.py`. No new event types are needed. Do not touch `src/orch/assets/`.
