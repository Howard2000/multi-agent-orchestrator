"""Load and validate orchestrator configuration."""

from collections.abc import Iterable
from dataclasses import dataclass, field
import math
import os
from pathlib import Path, PureWindowsPath
import re
from typing import Any, NoReturn

import yaml

from orch.locks import read_text_with_retry

CHECK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
PARSERS = ("none", "msbuild", "tsc", "regex", "eslint-json")
EFFORTS = ("low", "medium", "high", "xhigh")
AGY_MODES = ("accept-edits", "auto", "plan")
SANDBOXES = ("read-only", "workspace-write", "danger-full-access")
MERGE_METHODS = ("merge-commit", "squash", "rebase", "ff-only")
DEFAULT_BRANCH_NAME = "orch/{id}"
PLANNER_DISALLOWED_TOOLS = ("Bash", "Edit", "Write", "MultiEdit", "NotebookEdit",
                            "WebFetch", "WebSearch")


def planning_tasks_dir(planning_dir: Path, project: str) -> Path:
    return planning_dir / "tasks" / project


class ConfigError(Exception):
    """An invalid or unreadable configuration."""


def expand_env(value: str, *, source: Path, field: str) -> str:
    """Expand environment references once, preserving escaped and ordinary dollars."""
    parts: list[str] = []
    index = 0
    while index < len(value):
        if value.startswith("$$", index):
            parts.append("$")
            index += 2
        elif value.startswith("${", index):
            end = value.find("}", index + 2)
            if end == -1:
                raise ConfigError(f"{source}: {field} has an unterminated environment reference")
            name, separator, default = value[index + 2:end].partition(":-")
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None:
                raise ConfigError(f"{source}: {field} has invalid environment variable name {name!r}")
            replacement = os.environ.get(name)
            if not replacement:
                if not separator:
                    raise ConfigError(f"{source}: {field} environment variable {name} is unset or empty")
                replacement = default
            parts.append(replacement)
            index = end + 1
        else:
            parts.append(value[index])
            index += 1
    return "".join(parts)


@dataclass(frozen=True)
class Profile:
    name: str
    model: str | None = None
    effort: str | None = None
    worker: str = "codex"

    @property
    def model_label(self) -> str:
        return self.model or "default"

    @property
    def effort_label(self) -> str:
        return self.effort or "default"


_NOTIFICATION_KINDS = ("awaiting_review", "awaiting_human", "failed", "driver_dead", "quota", "autopilot")


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    data_dir: Path = field(default_factory=lambda: Path("~/.orch").expanduser())
    tray: bool = True
    notify: list[str] = field(default_factory=lambda: list(_NOTIFICATION_KINDS))


_DEFAULT_UNAVAILABLE_PATTERNS = ("at capacity", r"Reconnecting\.\.\. \d+/\d+")
_DEFAULT_SANDBOX_ERROR_PATTERNS = (
    "sandbox users missing or incompatible", "setup helper exited with status",
)


@dataclass(frozen=True)
class QuotaLimits:
    short: int = 100
    long: int = 100


@dataclass
class CodexConfig:
    wrapper: Path
    common_args: list[str]
    prompt_via_stdin: bool = True
    encoding: str = "utf-8"
    name: str = "codex"
    unavailable_patterns: list[str] = field(default_factory=lambda: list(_DEFAULT_UNAVAILABLE_PATTERNS))
    unavailable_after: int = 6
    sandbox_preflight: bool = True
    sandbox_preflight_cmd: list[str] = field(default_factory=lambda: ["whoami"])
    sandbox_repair_hint: str | None = None
    sandbox_error_patterns: list[str] = field(default_factory=lambda: list(_DEFAULT_SANDBOX_ERROR_PATTERNS))
    env: dict[str, str] = field(default_factory=dict)
    quota_patterns: list[str] = field(default_factory=list)
    quota_builtin_patterns: bool = True
    quota_after: int = 2
    home: Path | None = None
    use_credits: bool = False
    quota_limits: QuotaLimits = field(default_factory=QuotaLimits)

    def codex_home(self) -> Path:
        """Resolve the session directory root for display.

        Set home when a wrapper script sets CODEX_HOME internally, where orch cannot see it.
        """
        if self.home is not None:
            return self.home
        worker_home = next((value for key, value in self.env.items()
                            if key.casefold() == "codex_home"), None)
        return Path(worker_home or os.environ.get("CODEX_HOME") or "~/.codex").expanduser()


@dataclass
class ClaudeCodeConfig:
    name: str
    executable: str
    common_args: list[str]
    permission_mode: str = "acceptEdits"
    encoding: str = "utf-8"
    env: dict[str, str] = field(default_factory=dict)
    use_credits: bool = False
    quota_limits: QuotaLimits = field(default_factory=QuotaLimits)


@dataclass
class AntigravityConfig:
    name: str
    executable: str = "agy"
    common_args: list[str] = field(default_factory=list)
    mode: str = "accept-edits"
    sandbox: bool = True
    encoding: str = "utf-8"
    env: dict[str, str] = field(default_factory=dict)
    unavailable_patterns: list[str] = field(default_factory=lambda: list(_DEFAULT_UNAVAILABLE_PATTERNS))
    quota_patterns: list[str] = field(default_factory=list)
    quota_builtin_patterns: bool = True
    use_credits: bool = False
    quota_limits: QuotaLimits = field(default_factory=QuotaLimits)


WorkerConfig = CodexConfig | ClaudeCodeConfig | AntigravityConfig


@dataclass(frozen=True)
class PlannerConfig:
    executable: str = "claude"
    model: str | None = None
    common_args: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=lambda: ["Read", "Grep", "Glob"])
    timeout_min: int = 20
    max_turns: int = 30
    max_diff_kb: int = 200
    instructions: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    quota_patterns: list[str] = field(default_factory=list)
    unavailable_patterns: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ReviewerConfig:
    profile: str
    timeout_min: int = 20


@dataclass
class RolesConfig:
    reviewer: ReviewerConfig | None = None


@dataclass
class AutopilotConfig:
    max_tasks: int | None = None
    worker_token_budget: int = 3_000_000
    planner_token_budget: int = 2_000_000
    planner_cost_budget_usd: float | None = None
    max_failures: int | None = 3
    poll_interval_s: int = 10
    auto_restart: int = 1


@dataclass
class RoutingRule:
    tags: list[str]
    use: str


@dataclass
class Routing:
    rules: list[RoutingRule]
    default: str
    escalate_after_fix_rounds: int = 2
    ladder: list[str] = field(default_factory=list)


@dataclass
class Limits:
    max_parallel_workers: int = 2
    max_fix_rounds: int = 4
    max_review_rounds: int = 3
    turn_timeout_min: int = 120
    task_timeout_min: int | None = None
    token_budget_per_task: int | None = None
    auto_recover_driver: int = 1
    unavailable_retries: int = 2
    unavailable_backoff_s: list[int] = field(default_factory=lambda: [60, 300])
    quota_default_wait_min: int = 30
    quota_margin_s: int = 60
    quota_max_wait_h: int = 24


@dataclass
class PassIf:
    no_crash: bool = True
    log_forbid: list[str] = field(default_factory=list)


@dataclass
class TestSpec:
    name: str
    cmd: str
    cwd: str = "."
    timeout_sec: int = 120
    timeout_is_pass: bool = False
    pass_if: PassIf = field(default_factory=PassIf)


@dataclass
class BuildSpec:
    cmd: str
    cwd: str = "."
    timeout_min: int = 20
    error_parser: str = "msbuild"
    warning_baseline: str | None = None


@dataclass
class PrepareSpec:
    cmd: str
    cwd: str = "."
    timeout_sec: int = 600
    inputs: list[str] = field(default_factory=list)


@dataclass
class CheckSpec:
    name: str
    cmd: str
    cwd: str = "."
    timeout_sec: int = 600
    parser: str = "none"
    pattern: str | None = None
    warning_baseline: str | None = None
    timeout_is_pass: bool = False
    pass_if: PassIf = field(default_factory=PassIf)
    exclusive: bool = False
    run: str = "always"
    retry: int = 0

    @classmethod
    def from_build(cls, build: BuildSpec) -> "CheckSpec":
        return cls("build", build.cmd, build.cwd, timeout_sec=build.timeout_min * 60,
                   parser=build.error_parser, warning_baseline=build.warning_baseline)

    @classmethod
    def from_test(cls, test: TestSpec, *, exclusive: bool = False) -> "CheckSpec":
        return cls(test.name, test.cmd, test.cwd, timeout_sec=test.timeout_sec,
                   timeout_is_pass=test.timeout_is_pass, pass_if=test.pass_if, exclusive=exclusive)


DEFAULT_PROTECTED_BRANCHES = ("main", "master", "release/*", "hotfix/*")


@dataclass
class Project:
    name: str
    repo: Path
    base_branch: str
    worktree_root: Path
    isolation: str = "worktree"
    sandbox: str = "workspace-write"
    forbidden_paths: list[str] = field(default_factory=list)
    max_changed_files: int = 50
    standing_rules: Path | None = None
    build: BuildSpec | None = None
    tests: list[TestSpec] = field(default_factory=list)
    worker_temp: str = "worktree"
    validation: str = "auto"
    artifact_paths: list[str] = field(default_factory=list)
    planning_dir: Path = field(default_factory=Path.cwd)
    max_parallel_tasks: int | None = None
    # Cannot cover programs started by the worker inside its turn. For full
    # serialization use max_parallel_tasks: 1, or validation: orchestrator with
    # exclusive_tests: true.
    exclusive_tests: bool = False
    branch_name: str = DEFAULT_BRANCH_NAME
    merge_method: str = "merge-commit"
    delete_branch_after_merge: bool = True
    protected_branches: list[str] = field(default_factory=lambda: list(DEFAULT_PROTECTED_BRANCHES))
    integration_prefix: str = "dev/"
    checks: list[CheckSpec] | None = None
    prepare: list[PrepareSpec] = field(default_factory=list)

    def check_list(self) -> list[CheckSpec]:
        if self.checks is not None:
            return self.checks
        checks = [CheckSpec.from_build(self.build)] if self.build is not None else []
        checks.extend(CheckSpec.from_test(test, exclusive=self.exclusive_tests) for test in self.tests)
        return checks

    def checks_for(self, requested: Iterable[str] = ()) -> list[CheckSpec]:
        """Select checks in project order, including only requested opt-ins."""
        names = set(requested)
        return [check for check in self.check_list() if check.run == "always" or check.name in names]

    def supports_sandbox_validation(self, capabilities: dict[str, object]) -> bool:
        if self.checks is not None:
            return capabilities.get("sandbox_checks") is True
        return capabilities.get("sandbox_build") is True and (
            not self.tests or capabilities.get("sandbox_tests") is True
        )

    def task_branch(self, task_id: str, base: str) -> str:
        return self.branch_name.format(id=task_id, project=self.name, base=base)

    @property
    def tasks_dir(self) -> Path:
        return planning_tasks_dir(self.planning_dir, self.name)

    @property
    def plan_path(self) -> Path:
        return self.planning_dir / "plans" / f"{self.name}.yaml"

    @property
    def notes_dir(self) -> Path:
        return self.planning_dir / "progress" / self.name


@dataclass
class ApprovalsConfig:
    allow_yes: bool = False


@dataclass
class TuiConfig:
    glyphs: str = "unicode"


@dataclass
class Config:
    path: Path
    server: ServerConfig
    workers: dict[str, WorkerConfig]
    profiles: dict[str, Profile]
    ab_set: list[str]
    routing: Routing
    limits: Limits
    projects: dict[str, Project]
    planner: PlannerConfig = field(default_factory=PlannerConfig)
    autopilot: AutopilotConfig = field(default_factory=AutopilotConfig)
    tui: TuiConfig = field(default_factory=TuiConfig)
    roles: RolesConfig = field(default_factory=RolesConfig)
    approvals: ApprovalsConfig = field(default_factory=ApprovalsConfig)

    @property
    def codex(self) -> WorkerConfig:
        if "codex" not in self.workers:
            raise ConfigError(f"{self.path}: workers.codex is not configured")
        return self.workers["codex"]

    def profile(self, name: str) -> Profile:
        if name not in self.profiles:
            raise ConfigError(f"{self.path}: unknown profile {name!r}")
        return self.profiles[name]

    def project(self, name: str) -> Project:
        if name not in self.projects:
            raise ConfigError(f"{self.path}: unknown project {name!r}")
        return self.projects[name]


class _Reader:
    """Field-aware validation shared by nested config mappings."""

    def __init__(self, data: Any, source: Path, prefix: str = "") -> None:
        self.source = source
        self.prefix = prefix
        if not isinstance(data, dict):
            self.fail("", "must be a mapping")
        self.data = data

    def fail(self, key: str, message: str) -> NoReturn:
        location = ".".join(part for part in (self.prefix, key) if part)
        raise ConfigError(f"{self.source}: {location or 'config'} {message}")

    def section(self, key: str) -> "_Reader":
        value = self.data.get(key)
        return _Reader({} if value is None else value, self.source,
                       ".".join(filter(None, (self.prefix, key))))

    def reject_unknown(self, allowed: set[str]) -> None:
        for key in self.data:
            if key not in allowed:
                self.fail(str(key), "is an unknown key")

    def string(self, key: str, default: str | None = None) -> str:
        value = self.data.get(key, default)
        if not isinstance(value, str) or not value.strip():
            self.fail(key, "must be a nonempty string")
        return value

    def choice(self, key: str, choices: tuple[str, ...], default: str | None = None) -> str:
        value = self.string(key, default)
        if value not in choices:
            self.fail(key, f"must be one of {choices}")
        return value

    def integer(self, key: str, default: int, *, allow_zero: bool = False) -> int:
        value = self.data.get(key, default)
        if type(value) is not int or value < (0 if allow_zero else 1):
            self.fail(key, "must be a nonnegative integer" if allow_zero else "must be a positive integer")
        return value

    def percentage(self, key: str, default: int) -> int:
        value = self.integer(key, default)
        if value > 100:
            self.fail(key, "must be between 1 and 100")
        return value

    def boolean(self, key: str, default: bool) -> bool:
        value = self.data.get(key, default)
        if type(value) is not bool:
            self.fail(key, "must be a boolean")
        return value

    def items(self, key: str) -> list[Any]:
        value = self.data.get(key, [])
        if value is None:
            return []
        if not isinstance(value, list):
            self.fail(key, "must be a list")
        return value

    def strings(self, key: str) -> list[str]:
        value = self.items(key)
        if any(not isinstance(item, str) for item in value):
            self.fail(key, "must contain only strings")
        return list(value)

    def regexes(self, key: str, default: tuple[str, ...]) -> list[str]:
        patterns = self.strings(key) if key in self.data else list(default)
        for index, pattern in enumerate(patterns):
            try:
                re.compile(pattern, re.IGNORECASE)
            except (re.error, OverflowError, RecursionError) as exc:
                self.fail(f"{key}[{index}]", f"has an invalid regex: {exc}")
        return patterns

    def path(self, key: str, default: str | None = None, *, wrapper: bool = False, expand: bool = False) -> Path:
        try:
            text = self.string(key, default)
            if wrapper or expand:
                text = expand_env(text, source=self.source, field=".".join(filter(None, (self.prefix, key))))
            if wrapper and not any(char in text for char in ("/", "\\")) and not text.startswith("~"):
                return Path(text)
            value = Path(text).expanduser()
            return value if value.is_absolute() else self.source.resolve().parent / value
        except (ValueError, RuntimeError, OSError) as exc:
            self.fail(key, str(exc))

    def environment(self, key: str) -> dict[str, str]:
        value = self.data.get(key)
        location = ".".join(filter(None, (self.prefix, key)))
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ConfigError(f"{self.source}: {location} must be a mapping")
        result: dict[str, str] = {}
        names: set[str] = set()
        for name, item in value.items():
            item_location = f"{location}.{name}"
            if not isinstance(name, str) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None:
                raise ConfigError(f"{self.source}: {item_location} has an invalid environment variable name")
            folded = name.casefold()
            if folded in names:
                raise ConfigError(f"{self.source}: {item_location} duplicates an environment variable name ignoring case")
            names.add(folded)
            if not isinstance(item, str):
                raise ConfigError(f"{self.source}: {item_location} must be a string")
            item = expand_env(item, source=self.source, field=item_location)
            if item == "~" or item.startswith(("~/", "~\\")):
                item = os.path.expanduser(item)
            result[name] = item
        return result


def _pass_if(item: _Reader) -> PassIf:
    condition = item.section("pass_if")
    condition.reject_unknown({"no_crash", "log_forbid"})
    return PassIf(condition.boolean("no_crash", True), condition.strings("log_forbid"))


def _check_pattern(item: _Reader, parser: str) -> str | None:
    if parser != "regex":
        if "pattern" in item.data:
            item.fail("pattern", "is only valid for parser regex")
        return None
    pattern = item.string("pattern")
    try:
        groups = re.compile(pattern).groupindex.keys()
    except (re.error, OverflowError, RecursionError) as exc:
        item.fail("pattern", f"has an invalid regex: {exc}")
    if not {"file", "msg"}.issubset(groups):
        item.fail("pattern", "requires named groups 'file' and 'msg'")
    unknown = groups - {"file", "msg", "line", "col", "severity", "code"}
    if unknown:
        item.fail("pattern", f"has unknown named groups: {', '.join(sorted(unknown))}")
    return pattern


def _prepare(project: _Reader) -> list[PrepareSpec]:
    if project.data.get("prepare", []) is None:
        project.fail("prepare", "must be a list")
    entries = []
    for index, value in enumerate(project.items("prepare")):
        item = _Reader(value, project.source, f"{project.prefix}.prepare[{index}]")
        item.reject_unknown(set(PrepareSpec.__dataclass_fields__))
        if item.data.get("inputs", []) is None:
            item.fail("inputs", "must be a list")
        inputs = item.strings("inputs")
        for name in inputs:
            path = PureWindowsPath(name)
            if (not name.strip() or not path.parts or path.anchor or ".." in path.parts
                    or any(char in name for char in "*?[]:\x00") or name.endswith(("/", "\\"))):
                item.fail("inputs", f"expected a literal repository-relative file path, got {name!r}")
        entries.append(PrepareSpec(item.string("cmd"), item.string("cwd", PrepareSpec.cwd),
                                   item.integer("timeout_sec", PrepareSpec.timeout_sec), inputs))
    return entries


def _checks(project: _Reader) -> list[CheckSpec] | None:
    if "checks" not in project.data:
        return None
    for key in ("build", "tests", "exclusive_tests"):
        if key in project.data:
            project.fail("checks", f"cannot be combined with {key}")
    if project.data["checks"] is None:
        project.fail("checks", "must be a list")
    checks = []
    names: set[str] = set()
    for index, value in enumerate(project.items("checks")):
        item = _Reader(value, project.source, f"{project.prefix}.checks[{index}]")
        item.reject_unknown(set(CheckSpec.__dataclass_fields__))
        name = item.string("name")
        if not CHECK_NAME.fullmatch(name):
            item.fail("name", f"must match {CHECK_NAME.pattern}")
        if name in names:
            item.fail("name", f"duplicates check {name!r}")
        names.add(name)
        parser = item.choice("parser", PARSERS, CheckSpec.parser)
        retry = item.data.get("retry", CheckSpec.retry)
        if type(retry) is not int or retry not in (0, 1):
            item.fail("retry", "must be 0 or 1")
        checks.append(CheckSpec(
            name=name, cmd=item.string("cmd"), cwd=item.string("cwd", CheckSpec.cwd),
            timeout_sec=item.integer("timeout_sec", CheckSpec.timeout_sec),
            parser=parser, pattern=_check_pattern(item, parser),
            warning_baseline=(item.string("warning_baseline") if item.data.get("warning_baseline") is not None else None),
            timeout_is_pass=item.boolean("timeout_is_pass", CheckSpec.timeout_is_pass),
            pass_if=_pass_if(item), exclusive=item.boolean("exclusive", CheckSpec.exclusive),
            run=item.choice("run", ("always", "requested"), CheckSpec.run), retry=retry,
        ))
    return checks


def load_config(path: str | Path) -> Config:
    source = Path(path).expanduser()
    try:
        data = yaml.safe_load(read_text_with_retry(source, encoding="utf-8").lstrip("\ufeff"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"{source}: {exc}") from exc
    return parse_config(data, source)


def parse_config(data: dict, source: Path) -> Config:
    """Resolve Path fields from source; default routing prefers 'default', then first profile."""
    from orch.home import default_data_dir

    source = Path(source).expanduser()
    root = _Reader(data, source)
    root.reject_unknown({"version", "server", "codex", "workers", "profiles", "ab_set",
                         "routing", "limits", "projects", "planner", "autopilot", "tui", "roles", "approvals"})
    if type(data.get("version")) is not int or data["version"] != 1:
        root.fail("version", "must be 1")

    s = root.section("server")
    s.reject_unknown({"host", "port", "data_dir", "tray", "notify"})
    notify = s.strings("notify") if "notify" in s.data else list(_NOTIFICATION_KINDS)
    for kind in notify:
        if kind not in _NOTIFICATION_KINDS:
            s.fail("notify", f"contains an unknown notification kind {kind!r}")
    data_dir = s.path("data_dir") if "data_dir" in s.data else s.path("data_dir", default_data_dir(source))
    server = ServerConfig(s.string("host", "127.0.0.1"), s.integer("port", 8765),
                          data_dir, tray=s.boolean("tray", True), notify=notify)
    approval = root.section("approvals")
    approval.reject_unknown({"allow_yes"})
    approvals = ApprovalsConfig(approval.boolean("allow_yes", False))
    ui = root.section("tui")
    ui.reject_unknown({"glyphs"})
    tui = TuiConfig(ui.choice("glyphs", ("unicode", "ascii"), "unicode"))
    auto = root.section("autopilot")
    auto_defaults = AutopilotConfig()
    auto.reject_unknown(set(vars(auto_defaults)))
    cost = auto.data.get("planner_cost_budget_usd")
    if cost is not None and (type(cost) not in (int, float) or cost <= 0
                             or (isinstance(cost, float) and not math.isfinite(cost))):
        auto.fail("planner_cost_budget_usd", "must be a positive number or null")
    auto_values: dict[str, Any] = {"planner_cost_budget_usd": cost}
    for key, default in vars(auto_defaults).items():
        if key == "planner_cost_budget_usd":
            continue
        if key in {"max_tasks", "max_failures"} and auto.data.get(key, default) is None:
            auto_values[key] = None
        else:
            auto_values[key] = auto.integer(key, default, allow_zero=key == "auto_restart")
    autopilot = AutopilotConfig(**auto_values)
    planner_reader = root.section("planner")
    defaults = PlannerConfig()
    planner_reader.reject_unknown(set(vars(defaults)))
    for key in ("common_args", "allowed_tools", "quota_patterns", "unavailable_patterns"):
        if key in planner_reader.data and not isinstance(planner_reader.data[key], list):
            planner_reader.fail(key, "must be a list")
    if "env" in planner_reader.data and not isinstance(planner_reader.data["env"], dict):
        planner_reader.fail("env", "must be a mapping")
    tools = (planner_reader.strings("allowed_tools") if "allowed_tools" in planner_reader.data
             else defaults.allowed_tools)
    for tool in tools:
        name = re.split(r"[(\s]", tool.strip(), maxsplit=1)[0].casefold()
        if not name or tool.lstrip().startswith("-"):
            planner_reader.fail("allowed_tools", f"invalid tool name {tool!r}")
        if name in {tool.casefold() for tool in PLANNER_DISALLOWED_TOOLS}:
            planner_reader.fail("allowed_tools", f"contains forbidden tool {tool!r}")
    planner = PlannerConfig(
        executable=str(planner_reader.path("executable", defaults.executable, wrapper=True)),
        model=(planner_reader.string("model") if planner_reader.data.get("model") is not None else None),
        common_args=planner_reader.strings("common_args"),
        allowed_tools=tools,
        timeout_min=planner_reader.integer("timeout_min", defaults.timeout_min),
        max_turns=planner_reader.integer("max_turns", defaults.max_turns),
        max_diff_kb=planner_reader.integer("max_diff_kb", defaults.max_diff_kb),
        instructions=(planner_reader.path("instructions")
                      if planner_reader.data.get("instructions") is not None else None),
        env=planner_reader.environment("env"),
        quota_patterns=planner_reader.regexes("quota_patterns", ()),
        unavailable_patterns=planner_reader.regexes("unavailable_patterns", ()),
    )
    w = root.section("workers")
    if "codex" in data and "codex" in w.data:
        root.fail("workers.codex", "cannot be combined with the legacy codex section")
    workers: dict[str, WorkerConfig] = {}
    entries = [(name, w.section(name), False) for name in w.data
               if isinstance(name, str) and name.strip()]
    if len(entries) != len(w.data):
        w.fail("", "names must be nonempty strings")
    if "codex" in data:
        entries.append(("codex", root.section("codex"), True))
    for name, c, legacy in entries:
        kind = "codex" if legacy else c.choice("type", ("codex", "claude-code", "antigravity"))
        common_keys = {"common_args", "encoding", "env", "use_credits", "quota_limits"}
        if not legacy:
            common_keys.add("type")
        use_credits = c.boolean("use_credits", False)
        limits_reader = _Reader(c.data.get("quota_limits", {}), c.source, f"{c.prefix}.quota_limits")
        limits_reader.reject_unknown({"short", "long"})
        quota_limits = QuotaLimits(limits_reader.percentage("short", 100), limits_reader.percentage("long", 100))
        environment = c.environment("env")
        if kind == "codex":
            c.reject_unknown(common_keys | {"wrapper", "prompt_via_stdin",
                                           "unavailable_patterns", "unavailable_after",
                                           "quota_patterns", "quota_builtin_patterns", "quota_after",
                                           "sandbox_preflight", "sandbox_preflight_cmd",
                                           "sandbox_repair_hint", "sandbox_error_patterns", "home"})
            command = c.strings("sandbox_preflight_cmd") if "sandbox_preflight_cmd" in c.data else ["whoami"]
            if not command or not command[0].strip():
                c.fail("sandbox_preflight_cmd", "must start with a nonempty command")
            hint = c.data.get("sandbox_repair_hint")
            if hint is not None and not isinstance(hint, str):
                c.fail("sandbox_repair_hint", "must be a string or null")
            home_reader = _Reader(c.data, c.source, "workers.codex") if legacy else c
            workers[name] = CodexConfig(
                c.path("wrapper", wrapper=True), c.strings("common_args"),
                c.boolean("prompt_via_stdin", True), c.string("encoding", "utf-8"), name,
                unavailable_patterns=c.regexes("unavailable_patterns", _DEFAULT_UNAVAILABLE_PATTERNS),
                unavailable_after=c.integer("unavailable_after", 6),
                quota_patterns=c.regexes("quota_patterns", ()),
                quota_builtin_patterns=c.boolean("quota_builtin_patterns", True),
                quota_after=c.integer("quota_after", 2),
                sandbox_preflight=c.boolean("sandbox_preflight", True), sandbox_preflight_cmd=command,
                sandbox_repair_hint=hint,
                sandbox_error_patterns=c.regexes("sandbox_error_patterns", _DEFAULT_SANDBOX_ERROR_PATTERNS),
                env=environment,
                home=home_reader.path("home", expand=True) if "home" in c.data else None,
                use_credits=use_credits, quota_limits=quota_limits,
            )
        elif kind == "antigravity":
            c.reject_unknown(common_keys | {"executable", "mode", "sandbox",
                                           "unavailable_patterns", "quota_patterns",
                                           "quota_builtin_patterns"})
            executable = c.string("executable", "agy")
            if any(char in executable for char in ("/", "\\")) or executable.startswith("~"):
                executable = str(c.path("executable"))
            workers[name] = AntigravityConfig(
                name, executable, c.strings("common_args"),
                mode=c.choice("mode", AGY_MODES, "accept-edits"),
                sandbox=c.boolean("sandbox", True),
                encoding=c.string("encoding", "utf-8"),
                env=environment,
                unavailable_patterns=c.regexes("unavailable_patterns", _DEFAULT_UNAVAILABLE_PATTERNS),
                quota_patterns=c.regexes("quota_patterns", ()),
                quota_builtin_patterns=c.boolean("quota_builtin_patterns", True),
                use_credits=use_credits, quota_limits=quota_limits,
            )
        else:
            c.reject_unknown(common_keys | {"wrapper", "executable", "permission_mode"})
            if "wrapper" in c.data:
                if "executable" in c.data:
                    c.fail("wrapper", "cannot be combined with executable")
                executable = str(c.path("wrapper", wrapper=True))
            else:
                executable = c.string("executable")
                # Bare names use PATH; explicit paths resolve relative to the config.
                if any(char in executable for char in ("/", "\\")) or executable.startswith("~"):
                    executable = str(c.path("executable"))
            workers[name] = ClaudeCodeConfig(
                name, executable, c.strings("common_args"),
                c.string("permission_mode", "acceptEdits"), c.string("encoding", "utf-8"),
                environment,
                use_credits=use_credits, quota_limits=quota_limits,
            )
    p = root.section("profiles")
    if not p.data:
        p.fail("", "must contain at least one profile")
    profiles: dict[str, Profile] = {}
    for name in p.data:
        if not isinstance(name, str) or not name.strip():
            p.fail("", "names must be nonempty strings")
        item = p.section(name)
        item.reject_unknown({"model", "effort", "worker"})
        worker = item.string("worker", "codex")
        if worker not in workers:
            item.fail("worker", f"references unknown worker {worker!r}")
        model = item.string("model") if "model" in item.data else None
        effort = item.string("effort") if "effort" in item.data else None
        if effort is not None and not re.fullmatch(r"[a-z][a-z0-9_-]*", effort):
            item.fail("effort", "must match [a-z][a-z0-9_-]*")
        profiles[name] = Profile(name, model, effort, worker)

    roles_reader = root.section("roles")
    roles_reader.reject_unknown({"reviewer"})
    roles = RolesConfig()
    if "reviewer" in roles_reader.data:
        reviewer = roles_reader.section("reviewer")
        reviewer.reject_unknown({"profile", "timeout_min"})
        roles.reviewer = ReviewerConfig(
            reviewer.string("profile"), reviewer.integer("timeout_min", ReviewerConfig.timeout_min),
        )

    r = root.section("routing")
    r.reject_unknown({"rules", "default", "escalate"})
    rules: list[RoutingRule] = []
    for index, value in enumerate(r.items("rules")):
        rule = _Reader(value, source, f"routing.rules[{index}]")
        rule.reject_unknown({"tags", "use"})
        rules.append(RoutingRule(rule.strings("tags"), rule.string("use")))
    e = r.section("escalate")
    e.reject_unknown({"after_fix_rounds", "ladder"})
    routing = Routing(rules, r.string("default", "default" if "default" in profiles else next(iter(profiles))),
                      e.integer("after_fix_rounds", 2), e.strings("ladder"))
    references = [("routing.default", routing.default)]
    references.extend((f"routing.rules[{i}].use", rule.use) for i, rule in enumerate(rules))
    references.extend((f"routing.escalate.ladder[{i}]", name) for i, name in enumerate(routing.ladder))
    if roles.reviewer is not None:
        references.append(("roles.reviewer.profile", roles.reviewer.profile))
    for location, name in references:
        if name not in profiles:
            root.fail(location, f"references unknown profile {name!r}")
    lim = root.section("limits")
    limit_defaults = vars(Limits())
    lim.reject_unknown(set(limit_defaults))
    backoff_key = "unavailable_backoff_s"
    backoff = lim.items(backoff_key) if backoff_key in lim.data else limit_defaults[backoff_key]
    if not backoff or any(type(seconds) is not int or seconds < 0 for seconds in backoff):
        lim.fail(backoff_key, "must be a nonempty list of nonnegative integers")
    limits = Limits(
        **{key: lim.integer(key, value,
                            allow_zero=key in {"auto_recover_driver", "unavailable_retries", "quota_margin_s"})
           for key, value in limit_defaults.items()
           if key != backoff_key and (value is not None or lim.data.get(key) is not None)},
        unavailable_backoff_s=list(backoff),
    )

    projects: dict[str, Project] = {}
    project_entries = root.section("projects")
    for name in project_entries.data:
        if not isinstance(name, str) or not name.strip():
            project_entries.fail("", "names must be nonempty strings")
        item = project_entries.section(name)
        item.reject_unknown({"repo", "base_branch", "worktree_root", "isolation", "sandbox",
                             "forbidden_paths", "max_changed_files", "standing_rules", "build", "tests", "checks", "prepare",
                             "worker_temp", "validation", "artifact_paths", "planning_dir",
                             "max_parallel_tasks", "exclusive_tests", "branch_name", "merge_method",
                             "delete_branch_after_merge", "protected_branches", "integration_prefix"})
        prefix = item.string("integration_prefix", "dev/")
        if not prefix.endswith("/"):
            item.fail("integration_prefix", "must end with /")
        protected = list(DEFAULT_PROTECTED_BRANCHES)
        if "protected_branches" in item.data:
            if item.data["protected_branches"] is None:
                item.fail("protected_branches", "must be a list")
            protected = item.strings("protected_branches")
        checks = _checks(item)
        build = None
        if item.data.get("build") is not None:
            b = item.section("build")
            b.reject_unknown({"cmd", "cwd", "timeout_min", "error_parser", "warning_baseline"})
            build = BuildSpec(b.string("cmd"), b.string("cwd", "."), b.integer("timeout_min", 20),
                              b.choice("error_parser", ("msbuild", "none"), "msbuild"),
                              b.string("warning_baseline") if b.data.get("warning_baseline") is not None else None)
        tests: list[TestSpec] = []
        for index, value in enumerate(item.items("tests")):
            t = _Reader(value, source, f"projects.{name}.tests[{index}]")
            t.reject_unknown({"name", "cmd", "cwd", "timeout_sec", "timeout_is_pass", "pass_if"})
            tests.append(TestSpec(t.string("name"), t.string("cmd"), t.string("cwd", "."),
                                  t.integer("timeout_sec", 120), t.boolean("timeout_is_pass", TestSpec.timeout_is_pass),
                                  _pass_if(t)))
        projects[name] = Project(
            name, item.path("repo"), item.string("base_branch"), item.path("worktree_root"),
            item.choice("isolation", ("worktree", "in-place"), "worktree"),
            item.choice("sandbox", SANDBOXES, "workspace-write"), item.strings("forbidden_paths"),
            item.integer("max_changed_files", Project.max_changed_files),
            item.path("standing_rules") if item.data.get("standing_rules") is not None else None,
            build, tests, item.choice("worker_temp", ("worktree", "inherit"), "worktree"),
            item.choice("validation", ("orchestrator", "agent+verify", "auto"), "auto"),
            item.strings("artifact_paths"),
            item.path("planning_dir", "."),
            item.integer("max_parallel_tasks", 1) if item.data.get("max_parallel_tasks") is not None else None,
            item.boolean("exclusive_tests", False),
            item.string("branch_name", DEFAULT_BRANCH_NAME),
            item.choice("merge_method", MERGE_METHODS, "merge-commit"),
            item.boolean("delete_branch_after_merge", Project.delete_branch_after_merge),
            protected, prefix, checks=checks, prepare=_prepare(item),
        )
        project = projects[name]
        if project.prepare and project.isolation != "worktree":
            item.fail("prepare", "requires isolation: worktree")
        if re.search(r"[{}]", re.sub(r"\{(?:id|project|base)\}", "", project.branch_name)):
            item.fail("branch_name", "supports only {id}, {project}, and {base} placeholders")
        branch = project.task_branch("T-0001", project.base_branch)
        # git-check-ref-format --branch, without invoking Git while loading config.
        if (branch in {"@", "HEAD"} or branch.startswith("-") or branch.endswith(".")
                or ".." in branch or "@{" in branch or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", branch)
                or any(not part or part.startswith(".") or part.endswith(".lock")
                       for part in branch.split("/"))):
            item.fail("branch_name", f"renders an invalid Git branch name: {branch!r}")
    return Config(source, server, workers, profiles, root.strings("ab_set"), routing, limits, projects,
                  planner, autopilot, tui, roles, approvals)


def resolve_profile(config: Config, tags: list[str], explicit: str | None = None) -> Profile:
    if explicit is not None:
        return config.profile(explicit)
    for rule in config.routing.rules:
        if any(tag in rule.tags for tag in tags):
            return config.profile(rule.use)
    return config.profile(config.routing.default)


def escalate(config: Config, current: str) -> str | None:
    ladder = config.routing.ladder
    if current not in ladder:
        return None
    index = ladder.index(current) + 1
    return ladder[index] if index < len(ladder) else None
