# M1-01: config loading and task-spec parsing

Read first: `specs/_conventions.md`, `DESIGN.md` §4 and §5.

## Files
- create `src/orch/config.py`, `src/orch/taskspec.py`
- create `orch.example.yaml` (repo root)
- create `tests/test_config.py`, `tests/test_taskspec.py`

## 1. `orch.yaml` format (authoritative — DESIGN.md §4 has invalid YAML for routing; use this)

```yaml
version: 1
server:   { host: 127.0.0.1, port: 8765, data_dir: ~/.orch }
codex:
  wrapper: codex
  common_args: [--skip-git-repo-check, --json]
  prompt_via_stdin: true
  encoding: utf-8
profiles:
  quick:   { model: gpt-6-astra, effort: low }
  default: { model: gpt-6-astra, effort: medium }
  review:  { model: codex-auto-review, effort: medium }
ab_set: [gpt-6-astra, gpt-6-sol]          # top-level, list of model names
routing:
  rules:
    - { tags: [trivial, rename], use: quick }
  default: default
  escalate: { after_fix_rounds: 2, ladder: [quick, default] }
limits: { max_parallel_workers: 2, max_fix_rounds: 4, max_review_rounds: 3,
          turn_timeout_min: 30, task_timeout_min: 180, token_budget_per_task: 400000 }
projects:
  cpp-app:
    repo: D:/src/cpp-app
    base_branch: main
    worktree_root: D:/.orch-wt
    isolation: worktree            # worktree | in-place
    sandbox: workspace-write       # read-only | workspace-write | danger-full-access
    forbidden_paths: ["**/*.sln"]
    max_changed_files: 15
    standing_rules: rules/cpp-app.md  # optional
    build:                         # optional
      cmd: "..."
      cwd: .                       # optional, relative to repo/worktree
      timeout_min: 20
      error_parser: msbuild        # msbuild | none
      warning_baseline: .orch/cpp-app-warnings.txt   # optional
    tests:                         # optional list
      - name: smoke
        cwd: Code/Data
        cmd: "..."
        timeout_sec: 120
        timeout_is_pass: true      # default true: timeout = "ran to completion"
        pass_if: { no_crash: true, log_forbid: ["Exception"] }
```

## 2. `config.py` public API

```python
EFFORTS = ("low", "medium", "high", "xhigh")
SANDBOXES = ("read-only", "workspace-write", "danger-full-access")

class ConfigError(Exception): ...

@dataclass(frozen=True)
class Profile: name: str; model: str; effort: str

@dataclass
class ServerConfig: host: str = "127.0.0.1"; port: int = 8765; data_dir: Path = ~/.orch (expanded)
@dataclass
class CodexConfig: wrapper: Path; common_args: list[str]; prompt_via_stdin: bool = True; encoding: str = "utf-8"
@dataclass
class RoutingRule: tags: list[str]; use: str
@dataclass
class Routing: rules: list[RoutingRule]; default: str; escalate_after_fix_rounds: int = 2; ladder: list[str] = []
@dataclass
class Limits: (fields above with the shown defaults)
@dataclass
class PassIf: no_crash: bool = True; log_forbid: list[str] = []
@dataclass
class TestSpec: name: str; cmd: str; cwd: str = "."; timeout_sec: int = 120; timeout_is_pass: bool = True; pass_if: PassIf
@dataclass
class BuildSpec: cmd: str; cwd: str = "."; timeout_min: int = 20; error_parser: str = "msbuild"; warning_baseline: str | None = None
@dataclass
class Project: name; repo: Path; base_branch: str; worktree_root: Path; isolation = "worktree"; sandbox = "workspace-write";
               forbidden_paths: list[str] = []; max_changed_files: int = 15; standing_rules: Path | None = None;
               build: BuildSpec | None = None; tests: list[TestSpec] = []
@dataclass
class Config: path: Path; server; codex; profiles: dict[str, Profile]; ab_set: list[str]; routing: Routing; limits: Limits; projects: dict[str, Project]
    def profile(self, name: str) -> Profile        # ConfigError if unknown
    def project(self, name: str) -> Project        # ConfigError if unknown

def load_config(path: str | Path) -> Config
def parse_config(data: dict, source: Path) -> Config   # used by load_config; source dir resolves relative paths
def resolve_profile(config: Config, tags: list[str], explicit: str | None = None) -> Profile
def escalate(config: Config, current: str) -> str | None   # next profile name on the ladder, None if at top / not on ladder
```

Rules:
- `~` is expanded in all Path fields. `standing_rules` relative paths resolve against the config file's directory. `build.cwd`, `tests[].cwd`, `warning_baseline` stay as strings (resolved later against the worktree).
- `version` must be 1. Unknown top-level keys → ConfigError (catches typos). Missing optional sections use defaults; `codex.wrapper` and at least one profile are required.
- Validate: effort ∈ EFFORTS, sandbox ∈ SANDBOXES, isolation ∈ {worktree, in-place}, error_parser ∈ {msbuild, none}; every profile name referenced by `routing.rules[].use`, `routing.default`, `routing.escalate.ladder` exists; positive ints for limits/timeouts.
- `resolve_profile`: explicit name wins (must exist); else first rule where any task tag ∈ rule.tags; else `routing.default`.

## 3. `taskspec.py` public API

```python
class TaskSpecError(Exception): ...

@dataclass
class TaskSpec:
    id: str; project: str; title: str
    tags: list[str]; profile: str | None; files_hint: list[str]
    acceptance: list            # raw YAML items (strings or dicts), kept as-is
    body: str                   # markdown after the frontmatter, stripped
    source: Path | None

def parse_task_text(text: str, source: Path | None = None) -> TaskSpec
def parse_task(path: str | Path) -> TaskSpec
```

- Frontmatter: file starts with a `---` line, ends at the next `---` line; YAML mapping. Tolerate BOM and CRLF.
- Required: `id`, `project`, `title`. `id` must match `^[A-Za-z0-9][A-Za-z0-9._-]*$` (used in paths and branch names). Unknown frontmatter keys are allowed but ignored.
- Missing frontmatter or bad YAML → TaskSpecError naming the source.

## 4. `orch.example.yaml`
The full example from DESIGN.md §4 (all profiles quick/default/deep/max/review, C++ project with build + smoke test) rewritten in the valid format above. A test must load it successfully.

## 5. Tests (minimum)
- example file loads; defaults applied when sections omitted; `~` expansion; standing_rules relative resolution
- each validation error above raises ConfigError
- resolve_profile: explicit, tag match (first rule wins), default; escalate: middle/top/not-on-ladder
- taskspec: valid parse incl. body, BOM+CRLF, missing frontmatter, missing required field, bad id
