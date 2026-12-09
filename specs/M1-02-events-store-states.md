# M1-02: state machine, event log, task store

Read first: `specs/_conventions.md`, `DESIGN.md` §2 and §6, and the existing `src/orch/taskspec.py` (TaskSpec).

## Files
- create `src/orch/states.py`, `src/orch/events.py`, `src/orch/store.py`
- create `tests/test_states.py`, `tests/test_events.py`, `tests/test_store.py`

## 1. `states.py`

```python
class State(str, Enum):
    DRAFT, QUEUED, PREPARING, CODING, BUILDING, TESTING, FIXING, AUTO_REVIEW,
    AWAITING_REVIEW, CHANGES_REQUESTED, REVIEW_PASSED, AWAITING_HUMAN,
    MERGED, FAILED, ABANDONED          # values are the lowercase names, e.g. "awaiting_review"

TERMINAL: frozenset[State] = {MERGED, FAILED, ABANDONED}
class InvalidTransition(Exception): ...
def allowed_targets(src: State) -> frozenset[State]
def check_transition(src: State, dst: State) -> None   # raises InvalidTransition naming both states
```

Allowed transitions (exactly these):
- draft → queued; queued → preparing; preparing → coding
- coding → building | testing | auto_review | awaiting_review   (build/test steps may be absent; audit violation stops at awaiting_review)
- building → testing | fixing | auto_review | awaiting_review
- testing → fixing | auto_review | awaiting_review
- fixing → building | testing | awaiting_review
- auto_review → awaiting_review
- awaiting_review → review_passed | changes_requested
- changes_requested → coding
- review_passed → awaiting_human
- awaiting_human → merged | changes_requested
- every non-terminal state → failed | abandoned
- failed → queued (retry)
- nothing else (in particular no self-transitions, nothing out of merged/abandoned)

## 2. `events.py`

```python
EVENT_TYPES = frozenset({"state", "codex", "codex_event", "build", "test", "audit", "review", "human", "error"})

def now_iso() -> str      # local time with UTC offset, second precision, e.g. "2026-11-06T14:03:11+08:00"

class EventLog:
    def __init__(self, path: Path, task_id: str): ...
    def append(self, type: str, round: int | None = None, **fields) -> dict
    def read(self, types: set[str] | None = None) -> list[dict]
    def tail(self, n: int) -> list[dict]
```

- `append` builds `{"ts", "task", "round"?, "type", **fields}` (omit `round` when None), validates `type ∈ EVENT_TYPES` (ValueError otherwise), rejects fields named ts/task/type/round, writes one line `json.dumps(..., ensure_ascii=False)` + `\n`, UTF-8, flushes. Creates parent dirs. Thread-safe (a `threading.Lock` per instance is enough). Returns the event dict.
- `read` skips blank and malformed lines (a crash can leave a partial last line); returns [] if the file does not exist; optional type filter.
- Non-JSON-serialisable values (Path, Enum) are converted with `str()`/`.value`.

## 3. `store.py`

```python
class StoreError(Exception): ...

class TaskStore:
    def __init__(self, data_dir: Path): ...           # tasks live in data_dir / "tasks" / <id>
    def create(self, spec: TaskSpec, profile: str) -> TaskRecord   # StoreError if id exists
    def load(self, task_id: str) -> TaskRecord         # StoreError if missing
    def exists(self, task_id: str) -> bool
    def list(self) -> list[TaskRecord]                 # sorted by created time

class TaskRecord:
    id: str; dir: Path; meta: dict; events: EventLog
    @property state -> State
    @property round -> int                             # meta["round"], starts at 0
    def transition(self, dst: State, **fields) -> None
    def update(self, **fields) -> None                  # merge into meta and save
    def round_path(self, n: int, suffix: str) -> Path   # dir/rounds/r<n>.<suffix>, creates rounds/
    def spec(self) -> TaskSpec                           # parse dir/task.md
```

- `create`: makes the dir, copies the spec source text to `dir/task.md` (if `spec.source` is None, write a frontmatter+body rendering), writes `meta.json` = `{id, project, title, tags, profile, state: "draft", round: 0, created, updated, session: null, branch: null, worktree: null}`, appends a `state` event `{from: null, to: "draft"}`.
- `transition`: `check_transition`, set `meta.state`, `meta.updated`, save, then append `state` event `{from, to, **fields}` with the current round. Invalid → InvalidTransition and nothing written.
- Saving meta is atomic: write `meta.json.tmp` then `os.replace`.
- `meta.json` is UTF-8, `ensure_ascii=False`, indent 2.

## 4. Tests (minimum)
- every allowed transition passes; a representative set of disallowed ones raise (self, out of merged, draft→coding, awaiting_review→merged)
- events: append/read roundtrip incl. Chinese text, partial last line skipped, type filter, invalid type, reserved field, Path value serialised
- store: create → load roundtrip, duplicate id, transition writes meta + event, invalid transition leaves meta unchanged, list order, round_path
