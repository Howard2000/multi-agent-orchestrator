import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from orch.config import AntigravityConfig, ClaudeCodeConfig, CodexConfig, ConfigError, Limits, escalate, expand_env, load_config, parse_config, resolve_profile
from orch.config import QuotaLimits
from orch.config import BuildSpec, CheckSpec, PassIf, PlannerConfig, PrepareSpec, Project, TestSpec as Spec
from orch.workers import get_worker, merge_env


def test_approval_settings(data: dict, tmp_path: Path) -> None:
    source = tmp_path / "orch.yaml"
    assert not parse_config(data, source).approvals.allow_yes
    data["approvals"] = {"allow_yes": True}
    assert parse_config(data, source).approvals.allow_yes
    for invalid in ({"allow_yes": "true"}, {"allow_yes": 1}, {"allow": True}):
        data["approvals"] = invalid
        with pytest.raises(ConfigError, match="approvals"):
            parse_config(data, source)


def test_default_config_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from orch import cli

    repository = tmp_path / "installation"
    repository.mkdir()
    current = tmp_path / "current"
    current.mkdir()
    monkeypatch.chdir(current)
    monkeypatch.setattr(cli, "__file__", str(repository / "src/orch/cli.py"))
    local = current / "orch.yaml"
    fallback = repository / "orch.yaml"
    with pytest.raises(ConfigError) as error:
        cli._default_config_path()
    message = str(error.value)
    assert str(local) in message and str(fallback) in message
    assert "--config" in message and "ORCH_CONFIG" in message
    fallback.touch()
    assert cli._default_config_path() == fallback
    local.touch()
    assert cli._default_config_path() == Path("orch.yaml")


@pytest.fixture(autouse=True)
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "home"))


@pytest.fixture
def data() -> dict:
    return {
        "version": 1,
        "codex": {"wrapper": "~/bin/codex.cmd"},
        "profiles": {"default": {"model": "gpt-6-astra", "effort": "medium"}},
    }


@pytest.mark.parametrize(("value", "env", "expected"), [
    ("${ORCH_TEST_WRAPPER}", "custom", "custom"),
    ("${ORCH_TEST_WRAPPER:-codex}", None, "codex"),
    ("${ORCH_TEST_WRAPPER:-codex}", "", "codex"),
    ("${ORCH_TEST_WRAPPER:-}", None, ""),
    (r"${ORCH_TEST_WRAPPER:-C:\tools\codex.cmd}", None, r"C:\tools\codex.cmd"),
    ("${ORCH_TEST_WRAPPER:-~/some path/x.cmd}", None, "~/some path/x.cmd"),
    ("$${ORCH_TEST_WRAPPER} $$ $$$$", None, "${ORCH_TEST_WRAPPER} $ $$"),
    ("$name/$/end$", None, "$name/$/end$"),
    ("${ORCH_TEST_WRAPPER}", "${OTHER}$$", "${OTHER}$$"),
])
def test_expand_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                    value: str, env: str | None, expected: str) -> None:
    monkeypatch.delenv("ORCH_TEST_WRAPPER", raising=False)
    if env is not None:
        monkeypatch.setenv("ORCH_TEST_WRAPPER", env)
    assert expand_env(value, source=tmp_path / "orch.yaml", field="workers.codex.wrapper") == expected


@pytest.mark.parametrize("value", [
    "${ORCH_TEST_WRAPPER}", "${ORCH_TEST_WRAPPER", "${1INVALID}", "${BAD-NAME:-x}", "${}",
])
@pytest.mark.parametrize("env", [None, ""])
def test_expand_env_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                           value: str, env: str | None) -> None:
    monkeypatch.delenv("ORCH_TEST_WRAPPER", raising=False)
    if env is not None:
        monkeypatch.setenv("ORCH_TEST_WRAPPER", env)
    source = tmp_path / "orch.yaml"
    with pytest.raises(ConfigError) as error:
        expand_env(value, source=source, field="workers.codex.wrapper")
    assert str(source) in str(error.value)
    assert "workers.codex.wrapper" in str(error.value)
    if value == "${ORCH_TEST_WRAPPER}":
        assert "ORCH_TEST_WRAPPER" in str(error.value)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("env", [None, "custom", "bin/x.cmd", "~/bin/x.cmd"])
def test_wrapper_expansion(data: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                           legacy: bool, env: str | None) -> None:
    monkeypatch.delenv("ORCH_TEST_WRAPPER", raising=False)
    if env is not None:
        monkeypatch.setenv("ORCH_TEST_WRAPPER", env)
    data["codex"]["wrapper"] = "${ORCH_TEST_WRAPPER:-codex}"
    data["codex"]["common_args"] = ["${ORCH_TEST_WRAPPER}"]
    data["server"] = {"data_dir": "${ORCH_TEST_WRAPPER}"}
    if not legacy:
        data["workers"] = {"codex": {"type": "codex", **data.pop("codex")}}
    config = parse_config(data, tmp_path / "orch.yaml")
    expected = tmp_path / "bin/x.cmd" if env and "/" in env else Path(env or "codex")
    assert config.codex.wrapper == expected
    assert config.codex.common_args == ["${ORCH_TEST_WRAPPER}"]
    assert config.server.data_dir == tmp_path / "${ORCH_TEST_WRAPPER}"


@pytest.mark.parametrize("filename", ["orch.example.yaml", "examples/toy/orch.yaml"])
@pytest.mark.parametrize("env", [None, "~/bin/custom.cmd"])
def test_shared_config_wrappers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                filename: str, env: str | None) -> None:
    monkeypatch.delenv("ORCH_CODEX_WRAPPER", raising=False)
    if env is not None:
        monkeypatch.setenv("ORCH_CODEX_WRAPPER", env)
    config = load_config(Path(__file__).resolve().parents[1] / filename)
    assert config.codex.wrapper == (tmp_path / "bin/custom.cmd" if env else Path("codex"))


@pytest.mark.parametrize("env", [None, "claude", "~/bin/claude.cmd"])
def test_claude_wrapper_expansion(data: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                  env: str | None) -> None:
    monkeypatch.delenv("ORCH_TEST_WRAPPER", raising=False)
    if env is not None:
        monkeypatch.setenv("ORCH_TEST_WRAPPER", env)
    data["workers"] = {"claude": {"type": "claude-code", "wrapper": "${ORCH_TEST_WRAPPER:-claude}"}}
    config = parse_config(data, tmp_path / "orch.yaml")
    expected = str(tmp_path / "bin/claude.cmd") if env and env.startswith("~") else "claude"
    assert config.workers["claude"].executable == expected
    data["workers"]["claude"] = {"type": "claude-code", "executable": "${ORCH_TEST_WRAPPER}"}
    assert parse_config(data, tmp_path / "orch.yaml").workers["claude"].executable == "${ORCH_TEST_WRAPPER}"


def test_wrapper_home_reference(data: dict, tmp_path: Path) -> None:
    data["codex"]["wrapper"] = "${HOME}/bin/x.cmd"
    assert parse_config(data, tmp_path / "orch.yaml").codex.wrapper == tmp_path / "bin/x.cmd"


def test_example_loads(tmp_path: Path) -> None:
    config = load_config(Path(__file__).resolve().parents[1] / "orch.example.yaml")
    assert set(config.profiles) == {"quick", "default", "deep", "max", "review"}
    assert len(config.ab_set) == 5
    assert config.server.data_dir == tmp_path / ".orch"
    project = config.project("cpp-app")
    assert project.build is not None
    assert "MSBuild.exe" in project.build.cmd
    assert project.build.warning_baseline == ".orch/cpp-app-warnings.txt"
    assert project.tests[0].cwd == "Code/Data"
    assert project.tests[0].timeout_is_pass
    assert project.tests[0].pass_if.log_forbid == ["Exception", "崩溃"]


def test_defaults(data: dict, tmp_path: Path) -> None:
    config = parse_config(data, tmp_path / "orch.yaml")
    assert config.server.host == "127.0.0.1"
    assert config.server.port == 8765
    assert config.server.data_dir == tmp_path / ".orch"
    assert config.server.tray is True
    assert config.server.notify == ["awaiting_review", "awaiting_human", "failed", "driver_dead", "quota", "autopilot"]
    assert config.codex.wrapper == tmp_path / "bin/codex.cmd"
    assert config.codex.common_args == []
    assert config.codex.prompt_via_stdin
    assert config.codex.encoding == "utf-8"
    assert config.codex.unavailable_patterns == ["at capacity", r"Reconnecting\.\.\. \d+/\d+"]
    assert config.codex.unavailable_after == 6
    assert not config.codex.use_credits and config.codex.quota_limits == QuotaLimits(100, 100)
    assert config.codex.quota_patterns == []
    assert config.codex.quota_builtin_patterns and config.codex.quota_after == 2
    assert config.codex.sandbox_preflight is True
    assert config.codex.sandbox_preflight_cmd == ["whoami"]
    assert config.codex.sandbox_repair_hint is None
    assert config.codex.sandbox_error_patterns == [
        "sandbox users missing or incompatible", "setup helper exited with status",
    ]
    assert config.projects == {}
    assert config.ab_set == []
    assert config.limits == Limits()
    assert config.limits.auto_recover_driver == 1
    assert config.limits.turn_timeout_min == 120
    assert config.limits.task_timeout_min is None
    assert config.limits.token_budget_per_task is None
    assert config.limits.unavailable_retries == 2
    assert config.limits.unavailable_backoff_s == [60, 300]
    assert config.limits.quota_default_wait_min == 30
    assert config.limits.quota_margin_s == 60
    assert config.limits.quota_max_wait_h == 24
    assert config.routing.rules == []
    assert config.routing.default == "default"
    assert config.routing.escalate_after_fix_rounds == 2
    assert config.routing.ladder == []
    assert config.workers == {"codex": config.codex}
    assert config.codex.name == "codex" and config.profile("default").worker == "codex"
    assert config.codex.env == {}


def test_optional_task_limits_and_explicit_old_values(project_data: dict, tmp_path: Path) -> None:
    path = tmp_path / "orch.yaml"
    project_data["limits"] = {"task_timeout_min": None, "token_budget_per_task": None}
    assert parse_config(project_data, path).limits == Limits()
    project_data["limits"].update(turn_timeout_min=30, task_timeout_min=180, token_budget_per_task=400000)
    project_data["projects"]["demo"]["max_changed_files"] = 15
    config = parse_config(project_data, path)
    assert config.limits == Limits(turn_timeout_min=30, task_timeout_min=180, token_budget_per_task=400000)
    assert config.project("demo").max_changed_files == 15


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "extreme", "v2_fast-high", "a"])
def test_profile_effort(data: dict, tmp_path: Path, effort: str) -> None:
    data["profiles"]["default"]["effort"] = effort
    assert parse_config(data, tmp_path / "orch.yaml").profile("default").effort == effort


def test_reviewer_role(data: dict, tmp_path: Path) -> None:
    path = tmp_path / "orch.yaml"
    assert parse_config(data, path).roles.reviewer is None
    data["roles"] = {"reviewer": {"profile": "default"}}
    role = parse_config(data, path).roles.reviewer
    assert role is not None and (role.profile, role.timeout_min) == ("default", 20)
    data["roles"]["reviewer"]["timeout_min"] = 7
    role = parse_config(data, path).roles.reviewer
    assert role is not None and role.timeout_min == 7


@pytest.mark.parametrize("roles,field", [
    ({"writer": {}}, "roles.writer"),
    ({"reviewer": {}}, "roles.reviewer.profile"),
    ({"reviewer": {"profile": "unknown"}}, "roles.reviewer.profile"),
    ({"reviewer": {"profile": "default", "other": True}}, "roles.reviewer.other"),
    *[({"reviewer": {"profile": "default", "timeout_min": value}}, "roles.reviewer.timeout_min")
      for value in (True, 0, -1, 1.5, "20", None)],
])
def test_invalid_roles(data: dict, tmp_path: Path, roles: dict, field: str) -> None:
    data["roles"] = roles
    with pytest.raises(ConfigError, match=field):
        parse_config(data, tmp_path / "orch.yaml")


def test_planner_defaults(data: dict, tmp_path: Path) -> None:
    planner = parse_config(data, tmp_path / "orch.yaml").planner
    assert planner == PlannerConfig()
    assert planner.executable == "claude"
    assert planner.allowed_tools == ["Read", "Grep", "Glob"]
    assert (planner.timeout_min, planner.max_turns, planner.max_diff_kb) == (20, 30, 200)
    assert planner.model is planner.instructions is None
    assert planner.common_args == [] and planner.env == {}
    assert planner.quota_patterns == planner.unavailable_patterns == []
    data["planner"] = {"quota_patterns": ["credits"], "unavailable_patterns": ["busy"]}
    planner = parse_config(data, tmp_path / "orch.yaml").planner
    assert planner.quota_patterns == ["credits"] and planner.unavailable_patterns == ["busy"]


def test_planner_paths_and_env(data: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLANNER_EXECUTABLE", "bin/claude.cmd")
    data["planner"] = {"executable": "${PLANNER_EXECUTABLE}", "model": "sonnet",
                       "instructions": "rules/planner.md", "allowed_tools": ["Read"],
                       "env": {"EXAMPLE": "${PLANNER_EXECUTABLE}"}}
    planner = parse_config(data, tmp_path / "orch.yaml").planner
    assert Path(planner.executable) == tmp_path / "bin" / "claude.cmd"
    assert planner.instructions == tmp_path / "rules" / "planner.md"
    assert planner.model == "sonnet" and planner.allowed_tools == ["Read"]
    assert planner.env == {"EXAMPLE": "bin/claude.cmd"}


@pytest.mark.parametrize("tool", ["Bash", "Edit", "Write", "MultiEdit", "NotebookEdit",
                                  "WebFetch", "WebSearch", "Bash(git *)"])
def test_planner_forbidden_tools(data: dict, tmp_path: Path, tool: str) -> None:
    data["planner"] = {"allowed_tools": ["Read", tool]}
    with pytest.raises(ConfigError, match=r"planner\.allowed_tools.*forbidden"):
        parse_config(data, tmp_path / "orch.yaml")


@pytest.mark.parametrize(("field", "value"), [
    ("timeout_min", 0), ("timeout_min", True), ("max_turns", -1), ("max_diff_kb", 2.5),
    ("instructions", []), ("executable", 42), ("model", False), ("env", []),
    ("common_args", "verbose"), ("allowed_tools", [4]),
    ("quota_patterns", ["("]), ("unavailable_patterns", "busy"),
])
def test_planner_validation(data: dict, tmp_path: Path, field: str, value: Any) -> None:
    data["planner"] = {field: value}
    with pytest.raises(ConfigError, match=rf"planner\.{field}"):
        parse_config(data, tmp_path / "orch.yaml")


def test_server_tray_settings(data: dict, tmp_path: Path) -> None:
    data["server"] = {"tray": False, "notify": []}
    config = parse_config(data, tmp_path / "orch.yaml")
    assert config.server.tray is False
    assert config.server.notify == []


@pytest.mark.parametrize(("field", "value"), [
    ("notify", ["quota", "unknown"]), ("notify", "quota"), ("notify", [1]), ("tray", "false"),
])
def test_server_tray_validation(data: dict, tmp_path: Path, field: str, value: Any) -> None:
    data["server"] = {field: value}
    with pytest.raises(ConfigError, match=rf"server\.{field}"):
        parse_config(data, tmp_path / "orch.yaml")


@pytest.mark.parametrize("kind", ["codex", "claude-code", "legacy"])
def test_worker_environment(data: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                            kind: str) -> None:
    monkeypatch.setenv("ORCH_ENV_VALUE", "expanded")
    environment = {
        "FROM_ENV": "${ORCH_ENV_VALUE}", "DEFAULTED": "${MISSING_ORCH_ENV:-fallback}",
        "HOME_PATH": "~/worker", "TILDE_INSIDE": "a~b", "EMPTY": "",
    }
    if kind == "legacy":
        data["codex"]["env"] = environment
        worker = parse_config(data, tmp_path / "orch.yaml").codex
    else:
        del data["codex"]
        worker_data = ({"type": "codex", "wrapper": "codex"} if kind == "codex"
                       else {"type": "claude-code", "executable": "claude"})
        worker_data["env"] = environment
        data["workers"] = {"worker": worker_data}
        data["profiles"]["default"]["worker"] = "worker"
        worker = parse_config(data, tmp_path / "orch.yaml").workers["worker"]
    assert worker.env == {
        "FROM_ENV": "expanded", "DEFAULTED": "fallback",
        "HOME_PATH": os.path.expanduser("~/worker"), "TILDE_INSIDE": "a~b", "EMPTY": "",
    }


@pytest.mark.parametrize("value,key", [
    ([], None), ("bad", None), ({"NUMBER": 1}, "NUMBER"), ({"BOOL": True}, "BOOL"),
    ({"NULL": None}, "NULL"), ({"LIST": []}, "LIST"), ({"bad-key": "x"}, "bad-key"),
    ({"Path": "one", "PATH": "two"}, "PATH"),
])
def test_worker_environment_validation(data: dict, tmp_path: Path, value: Any,
                                       key: str | None) -> None:
    data["codex"]["env"] = value
    with pytest.raises(ConfigError) as error:
        parse_config(data, tmp_path / "invalid.yaml")
    message = str(error.value)
    # The fixture uses the legacy top-level codex section, so the field is codex.env.
    assert "invalid.yaml: codex.env" in message
    if key:
        assert key in message


def test_worker_environment_error_names_workers_field(data: dict, tmp_path: Path) -> None:
    worker = data.pop("codex")
    worker.update({"type": "codex", "env": {"NUMBER": 1}})
    data["workers"] = {"alt": worker}
    data["profiles"]["default"]["worker"] = "alt"
    with pytest.raises(ConfigError, match=r"invalid\.yaml: workers\.alt\.env\.NUMBER must be a string"):
        parse_config(data, tmp_path / "invalid.yaml")


@pytest.mark.parametrize("legacy", [False, True])
def test_codex_home_config(data: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool) -> None:
    monkeypatch.delenv("ORCH_TEST_CODEX_HOME", raising=False)
    settings = data["codex"]
    if not legacy:
        del data["codex"]
        settings["type"] = "codex"
        data["workers"] = {"codex": settings}
    path = tmp_path / "config" / "orch.yaml"
    settings["home"] = "${ORCH_TEST_CODEX_HOME:-sessions}"
    assert parse_config(data, path).codex.home == path.parent / "sessions"
    monkeypatch.setenv("ORCH_TEST_CODEX_HOME", "~/custom")
    assert parse_config(data, path).codex.home == tmp_path / "custom"
    settings["home"] = 42
    with pytest.raises(ConfigError, match=r"workers\.codex\.home must be a nonempty string"):
        parse_config(data, path)


def test_codex_home_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "process"))
    worker = CodexConfig(Path("codex"), [], env={"Codex_Home": str(tmp_path / "worker")}, home=tmp_path / "configured")
    assert worker.codex_home() == tmp_path / "configured"
    worker.home = None
    assert worker.codex_home() == tmp_path / "worker"
    worker.env.clear()
    assert worker.codex_home() == tmp_path / "process"
    monkeypatch.delenv("CODEX_HOME")
    assert worker.codex_home() == tmp_path / ".codex"


def test_merge_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORCH_MERGE_BASE", "inherited")
    assert merge_env() is None
    assert merge_env(None, {}) is None
    merged = merge_env({"ORCH_MERGE_BASE": "configured", "ORCH_MERGE_CONFIG": "yes"},
                       {"ORCH_MERGE_BASE": "called"})
    assert merged is not None
    assert merged["ORCH_MERGE_BASE"] == "called" and merged["ORCH_MERGE_CONFIG"] == "yes"


@pytest.mark.skipif(os.name != "nt", reason="Windows environment names are case-insensitive")
def test_merge_env_case_insensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORCH_CASE_NAME", "inherited")
    merged = merge_env({"orch_case_name": "configured"}, {"Orch_Case_Name": "called"})
    assert merged is not None
    matches = [(key, value) for key, value in merged.items() if key.casefold() == "orch_case_name"]
    assert matches == [("Orch_Case_Name", "called")]


def test_planning_paths(data: dict, tmp_path: Path) -> None:
    data["projects"] = {"demo": {"repo": "repo", "base_branch": "main", "worktree_root": "wt"}}
    source = tmp_path / "orch.yaml"
    project = parse_config(data, source).project("demo")
    assert project.planning_dir == tmp_path
    assert project.tasks_dir == tmp_path / "tasks/demo"
    assert project.plan_path == tmp_path / "plans/demo.yaml"
    assert project.notes_dir == tmp_path / "progress/demo"
    data["projects"]["demo"]["planning_dir"] = "shared"
    assert parse_config(data, source).project("demo").planning_dir == tmp_path / "shared"
    data["projects"]["demo"]["planning_dir"] = str(tmp_path / "absolute")
    assert parse_config(data, source).project("demo").planning_dir == tmp_path / "absolute"
    data["projects"]["demo"]["planning_dir"] = 123
    with pytest.raises(ConfigError, match="planning_dir"):
        parse_config(data, source)


def test_worker_quota_settings(data: dict, tmp_path: Path) -> None:
    data["workers"] = {
        "codex": {"type": "codex", **data.pop("codex"), "use_credits": True, "quota_limits": {"long": 72}},
        "demo": {"type": "claude-code", "executable": "demo", "quota_limits": {"short": 81}},
        "toy": {"type": "antigravity"},
    }
    for name in ("demo", "toy"):
        data["profiles"][name] = {"worker": name, "model": "demo", "effort": "low"}
    config = parse_config(data, tmp_path / "orch.yaml")
    assert config.codex.use_credits and config.codex.quota_limits == QuotaLimits(100, 72)
    assert config.workers["demo"].quota_limits == QuotaLimits(81, 100)
    for name in ("demo", "toy"):
        assert not config.workers[name].use_credits
        assert get_worker(config, config.profile(name)).remaining_quota() is None


@pytest.mark.parametrize("settings,field", [
    ({"use_credits": "true"}, "use_credits"), ({"use_credits": 1}, "use_credits"),
    ({"quota_limits": None}, "quota_limits"), ({"quota_limits": []}, "quota_limits"),
    ({"quota_limits": {"short": 0}}, "quota_limits.short"),
    ({"quota_limits": {"long": 101}}, "quota_limits.long"),
    ({"quota_limits": {"short": True}}, "quota_limits.short"),
    ({"quota_limits": {"long": 75.5}}, "quota_limits.long"),
    ({"quota_limits": {"demo": 70}}, "quota_limits.demo"),
])
def test_invalid_quota_settings(data: dict, tmp_path: Path, settings: dict, field: str) -> None:
    data["workers"] = {"codex": {"type": "codex", **data.pop("codex"), **settings}}
    with pytest.raises(ConfigError, match=f"workers.codex.{field}"):
        parse_config(data, tmp_path / "orch.yaml")


def test_workers(data: dict, tmp_path: Path) -> None:
    data["workers"] = {
        "codex": {"type": "codex", **data.pop("codex")},
        "claude": {"type": "claude-code", "executable": "claude", "common_args": ["--verbose"],
                   "permission_mode": "acceptEdits", "encoding": "utf-8"},
    }
    data["profiles"]["claude-default"] = {"worker": "claude", "model": "sonnet", "effort": "medium"}
    config = parse_config(data, tmp_path / "orch.yaml")
    assert isinstance(config.codex, CodexConfig)
    assert config.workers["claude"] == ClaudeCodeConfig("claude", "claude", ["--verbose"])
    for profile_name, worker_type in [("default", "codex"), ("claude-default", "claude-code")]:
        profile = config.profile(profile_name)
        worker = get_worker(config, profile)
        assert worker.name == profile.worker and worker.type == worker_type


@pytest.mark.parametrize("executable", ["claude", "bin/claude.cmd", "~/bin/claude.cmd"])
def test_claude_only(data: dict, tmp_path: Path, executable: str) -> None:
    del data["codex"]
    data["workers"] = {"claude": {"type": "claude-code", "executable": executable}}
    data["profiles"]["default"]["worker"] = "claude"
    config = parse_config(data, tmp_path / "orch.yaml")
    worker = config.workers["claude"]
    assert isinstance(worker, ClaudeCodeConfig)
    assert worker.executable == ("claude" if executable == "claude" else str(tmp_path / "bin/claude.cmd"))
    assert worker.common_args == [] and worker.permission_mode == "acceptEdits" and worker.encoding == "utf-8"
    with pytest.raises(ConfigError, match="workers.codex"):
        _ = config.codex


def test_legacy_with_other_worker(data: dict, tmp_path: Path) -> None:
    data["workers"] = {"claude": {"type": "claude-code", "executable": "claude"}}
    assert set(parse_config(data, tmp_path / "orch.yaml").workers) == {"codex", "claude"}


def test_duplicate_codex(data: dict, tmp_path: Path) -> None:
    data["workers"] = {"codex": {"type": "codex", "wrapper": "wrapper.cmd"}}
    with pytest.raises(ConfigError, match="workers.codex.*legacy codex"):
        parse_config(data, tmp_path / "orch.yaml")


def test_unknown_worker(data: dict, tmp_path: Path) -> None:
    data["profiles"]["default"]["worker"] = "missing"
    with pytest.raises(ConfigError, match="profiles.default.worker.*missing"):
        parse_config(data, tmp_path / "orch.yaml")


@pytest.mark.parametrize("worker,field", [
    ({"type": "codex", "wrapper": "wrapper.cmd", "executable": "claude"}, "executable"),
    ({"type": "claude-code", "executable": "claude", "wrapper": "wrapper.cmd"}, "wrapper"),
    ({"type": "claude-code", "executable": "claude", "prompt_via_stdin": True}, "prompt_via_stdin"),
    ({"type": "codex", "wrapper": "wrapper.cmd", "permission_mode": "acceptEdits"}, "permission_mode"),
    ({"type": "codex"}, "wrapper"),
    ({"type": "claude-code"}, "executable"),
    ({"type": "unknown"}, "type"),
    ({"wrapper": "wrapper.cmd"}, "type"),
    ({"type": "claude-code", "executable": "claude", "common_args": "bad"}, "common_args"),
])
def test_worker_validation(data: dict, tmp_path: Path, worker: dict, field: str) -> None:
    data["workers"] = {"test": worker}
    with pytest.raises(ConfigError, match=f"workers.test.{field}"):
        parse_config(data, tmp_path / "orch.yaml")


def test_single_named_profile(data: dict, tmp_path: Path) -> None:
    data["profiles"]["only"] = data["profiles"].pop("default")
    assert resolve_profile(parse_config(data, tmp_path / "orch.yaml"), []).name == "only"


@pytest.fixture
def project_data(data: dict) -> dict:
    data["projects"] = {"demo": {"repo": "~/repo", "base_branch": "main", "worktree_root": "~/wt"}}
    return data


@pytest.mark.parametrize("value", [None, True, False])
def test_timeout_and_branch_defaults(project_data: dict, tmp_path: Path, value: bool | None) -> None:
    project = project_data["projects"]["demo"]
    test = dict(name="unit", cmd="verify")
    project["tests"] = [test]
    if value is not None:
        test["timeout_is_pass"] = value
        project["delete_branch_after_merge"] = value
    settings = parse_config(project_data, tmp_path / "orch.yaml").project("demo")
    assert not Spec("unit", "verify").timeout_is_pass
    assert settings.check_list()[0].timeout_is_pass is (value is True)
    assert settings.delete_branch_after_merge is (value is not False)


def test_check_list_tracks_build_and_tests(tmp_path: Path) -> None:
    project = Project("demo", tmp_path, "main", tmp_path / "wt")
    assert project.check_list() == []

    project.build = BuildSpec("compile", "src", 3, "msbuild", "warnings.txt")
    build = CheckSpec("build", "compile", "src", 180, "msbuild", warning_baseline="warnings.txt")
    assert project.check_list() == [build]

    rules = PassIf(no_crash=False, log_forbid=["Exception"])
    project.tests = [Spec("smoke", "run", "bin", 45, True, rules),
                     Spec("unit", "verify", timeout_sec=90, timeout_is_pass=False)]
    smoke = CheckSpec("smoke", "run", "bin", 45, timeout_is_pass=True, pass_if=rules)
    unit = CheckSpec("unit", "verify", timeout_sec=90)
    assert project.check_list() == [build, smoke, unit]

    project.exclusive_tests = True
    assert [check.exclusive for check in project.check_list()] == [False, True, True]
    project.build = None
    smoke.exclusive = unit.exclusive = True
    assert project.check_list() == [smoke, unit]


def test_check_list_explicit_override(tmp_path: Path) -> None:
    checks = [CheckSpec("types", "tsc", parser="tsc")]
    project = Project("demo", tmp_path, "main", tmp_path / "wt", build=BuildSpec("compile"),
                      tests=[Spec("smoke", "run")], checks=checks)
    assert project.check_list() is checks
    checks.clear()
    assert project.check_list() is checks


def test_requested_checks_and_retry(project_data: dict, tmp_path: Path) -> None:
    project_data["projects"]["demo"]["checks"] = [
        {"name": "lint", "cmd": "lint"},
        {"name": "balance", "cmd": "balance", "run": "requested", "retry": 1},
        {"name": "unit", "cmd": "unit", "run": "always", "retry": 0},
    ]
    project = parse_config(project_data, tmp_path / "orch.yaml").project("demo")
    assert [(c.run, c.retry) for c in project.check_list()] == [("always", 0), ("requested", 1), ("always", 0)]
    assert [c.name for c in project.checks_for()] == ["lint", "unit"]
    assert project.checks_for(["unit", "balance", "balance"]) == project.check_list()


@pytest.mark.parametrize("section", ["build", "tests"])
@pytest.mark.parametrize(("field", "value"), [("run", "always"), ("retry", 1)])
def test_check_options_rejected_on_legacy_entries(project_data: dict, tmp_path: Path, section: str,
                                                  field: str, value: object) -> None:
    item = {"cmd": "demo", field: value}
    project_data["projects"]["demo"][section] = item if section == "build" else [{"name": "unit", **item}]
    with pytest.raises(ConfigError, match=field):
        parse_config(project_data, tmp_path / "orch.yaml")


def test_checks(project_data: dict, tmp_path: Path) -> None:
    demo = project_data["projects"]["demo"]
    pattern = r"(?P<file>.+):(?P<line>\d+):(?P<col>\d+) (?P<severity>\w+) (?P<code>\w+): (?P<msg>.+)"
    demo["checks"] = [
        {"name": "unit", "cmd": "run"},
        {"name": "2.Lint_demo-x", "cmd": "lint", "cwd": "src", "parser": "regex", "pattern": pattern,
         "warning_baseline": "warnings.txt", "timeout_sec": 45, "timeout_is_pass": True, "exclusive": True,
         "pass_if": {"no_crash": False, "log_forbid": ["Exception"]}},
        {"name": "types", "cmd": "tsc", "parser": "tsc"},
        {"name": "lint", "cmd": "eslint", "parser": "eslint-json"},
    ]
    project = parse_config(project_data, tmp_path / "orch.yaml").project("demo")
    assert project.checks == project.check_list() == [
        CheckSpec("unit", "run", ".", 600, "none", None, None, False, PassIf(True, []), False),
        CheckSpec("2.Lint_demo-x", "lint", "src", 45, "regex", pattern, "warnings.txt",
                  True, PassIf(False, ["Exception"]), True),
        CheckSpec("types", "tsc", parser="tsc"),
        CheckSpec("lint", "eslint", parser="eslint-json"),
    ]
    demo["checks"] = []
    project = parse_config(project_data, tmp_path / "orch.yaml").project("demo")
    assert project.checks == project.check_list() == []


@pytest.mark.parametrize(("field", "value"), [("build", None), ("tests", []), ("exclusive_tests", False)])
def test_checks_conflict(project_data: dict, tmp_path: Path, field: str, value: object) -> None:
    project_data["projects"]["demo"].update({"checks": [], field: value})
    with pytest.raises(ConfigError, match=rf"projects\.demo\.checks.*{field}"):
        parse_config(project_data, tmp_path / "orch.yaml")


@pytest.mark.parametrize(("changes", "field"), [
    ({"name": "unit"}, "name"),
    ({"name": "_lint"}, "name"),
    ({"name": "lint/all"}, "name"),
    ({"name": "bad name"}, "name"),
    ({"parser": "unknown"}, "parser"),
    ({"parser": "regex"}, "pattern"),
    ({"parser": "tsc", "pattern": "(?P<file>.+)(?P<msg>.*)"}, "pattern"),
    ({"parser": "regex", "pattern": "["}, "pattern"),
    ({"parser": "regex", "pattern": "(?P<file>.*)"}, "pattern"),
    ({"parser": "regex", "pattern": "(?P<msg>.*)"}, "pattern"),
    ({"parser": "regex", "pattern": "(?P<file>.*)(?P<msg>.*)(?P<column>.*)"}, "pattern"),
    ({"exclusive": "yes"}, "exclusive"),
    *(({"run": value}, "run") for value in ("", "never", "Requested", "requested ", None, 0, True, [], {})),
    *(({"retry": value}, "retry") for value in (-1, 2, 1.0, "1", True, False, None, [], {})),
    ({"timeout_sec": 0}, "timeout_sec"),
    ({"pass_if": {"log_forbid": [1]}}, "pass_if.log_forbid"),
    ({"pass_if": {"unknown": True}}, "pass_if.unknown"),
    ({"unknown": 1}, "unknown"),
])
def test_invalid_check(project_data: dict, tmp_path: Path, changes: dict, field: str) -> None:
    project_data["projects"]["demo"]["checks"] = [
        {"name": "unit", "cmd": "run"}, {"name": "lint", "cmd": "lint", **changes},
    ]
    with pytest.raises(ConfigError) as error:
        parse_config(project_data, tmp_path / "orch.yaml")
    assert f"projects.demo.checks[1].{field}" in str(error.value)


def test_project_defaults_and_paths(project_data: dict, tmp_path: Path) -> None:
    source = tmp_path / "config/orch.yaml"
    project_data["projects"]["demo"]["standing_rules"] = "rules/demo.md"
    p = parse_config(project_data, source).project("demo")
    assert (p.branch_name, p.merge_method, p.delete_branch_after_merge) == ("orch/{id}", "merge-commit", True)
    assert p.protected_branches == ["main", "master", "release/*", "hotfix/*"]
    assert p.integration_prefix == "dev/"
    assert p.repo == tmp_path / "repo"
    assert p.worktree_root == tmp_path / "wt"
    assert p.standing_rules == source.parent / "rules/demo.md"
    assert (p.isolation, p.sandbox, p.max_changed_files) == ("worktree", "workspace-write", 50)
    assert p.build is None and p.tests == [] and p.forbidden_paths == []
    assert p.worker_temp == "worktree"
    project_data["projects"]["demo"].update(
        repo="repo", worktree_root="wt", standing_rules="~/rules.md",
        protected_branches=["stable*"], integration_prefix="milestones/",
        build={"cmd": "build"}, tests=[{"name": "smoke", "cmd": "test"}], worker_temp="inherit",
    )
    p = parse_config(project_data, source).project("demo")
    assert p.repo == source.parent / "repo"
    assert p.protected_branches == ["stable*"] and p.integration_prefix == "milestones/"
    assert p.worker_temp == "inherit"
    assert p.worktree_root == source.parent / "wt"
    assert p.standing_rules == tmp_path / "rules.md"
    assert p.build is not None
    assert (p.build.cwd, p.build.timeout_min, p.build.error_parser) == (".", 20, "msbuild")
    assert p.build.warning_baseline is None
    assert p.tests[0].cwd == "." and p.tests[0].timeout_sec == 120
    assert not p.tests[0].timeout_is_pass and p.tests[0].pass_if.no_crash
    assert p.tests[0].pass_if.log_forbid == []


@pytest.mark.parametrize("template", ["{other}", "{id!r}", "{id[0]}", "{base", "bad..{id}",
                                      "{id}/.hidden", "{project}.lock/{id}", "-bad", "bad//{id}",
                                      "bad@{id} ", "bad*", "{id}.", "HEAD"])
def test_invalid_branch_template(project_data: dict, tmp_path: Path, template: str) -> None:
    project_data["projects"]["demo"]["branch_name"] = template
    with pytest.raises(ConfigError, match=r"projects\.demo\.branch_name"):
        parse_config(project_data, tmp_path / "orch.yaml")


@pytest.mark.parametrize(("field", "value"), [
    ("version", 2), ("version", True), ("version", "1"), ("version", None),
    ("typo", {}), ("codex", {}), ("profiles", {}),
    *[("profiles.default.effort", value) for value in
      ("high -c x=y", "high\n", "High", "-high", "_high", "2high", "high.foo", "é", "", 2)],
    ("limits.turn_timeout_min", None),
    ("projects.demo.sandbox", "unsafe"), ("projects.demo.isolation", "copy"),
    ("projects.demo.merge_method", "fast"), ("projects.demo.delete_branch_after_merge", "yes"),
    ("projects.demo.integration_prefix", ""), ("projects.demo.integration_prefix", "dev"),
    ("projects.demo.protected_branches", "main"), ("projects.demo.protected_branches", [1]),
    ("projects.demo.worker_temp", "elsewhere"),
    ("projects.demo.build.error_parser", "gcc"),
    ("projects.demo.build.timeout_min", 0),
    ("routing.default", "missing"),
    ("routing.rules", [{"tags": [], "use": "missing"}]),
    ("routing.escalate.ladder", ["missing"]),
    ("routing.escalate.after_fix_rounds", 0),
    ("projects.demo.tests", [{"name": "smoke", "cmd": "test", "timeout_sec": -1}]),
    ("server", []), ("codex.common_args", "--json"),
    ("codex.prompt_via_stdin", "true"),
])
def test_validation(project_data: dict, tmp_path: Path, field: str, value: Any) -> None:
    project_data["projects"]["demo"]["build"] = {"cmd": "build"}
    target = project_data
    keys = field.split(".")
    for key in keys[:-1]:
        target = target.setdefault(key, {})
    target[keys[-1]] = value
    with pytest.raises(ConfigError) as error:
        parse_config(project_data, tmp_path / "invalid.yaml")
    assert "invalid.yaml" in str(error.value)
    assert field in str(error.value)


@pytest.mark.parametrize("field", [
    field for field, default in vars(Limits()).items() if type(default) is int or default is None
])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "2"])
def test_positive_integer_limits(data: dict, tmp_path: Path, field: str, value: Any) -> None:
    data["limits"] = {field: value}
    if field in {"auto_recover_driver", "unavailable_retries", "quota_margin_s"} and value == 0:
        assert getattr(parse_config(data, tmp_path / "orch.yaml").limits, field) == 0
        return
    with pytest.raises(ConfigError, match=field):
        parse_config(data, tmp_path / "orch.yaml")


def test_unavailable_config(data: dict, tmp_path: Path) -> None:
    data["workers"] = {"custom": {"type": "codex", **data.pop("codex"),
                                  "unavailable_after": 3, "unavailable_patterns": ["overloaded"]}}
    data["profiles"]["default"]["worker"] = "custom"
    data["limits"] = {"unavailable_retries": 1, "unavailable_backoff_s": [0, 1]}
    config = parse_config(data, tmp_path / "orch.yaml")
    worker = config.workers["custom"]
    assert isinstance(worker, CodexConfig)
    assert worker.unavailable_patterns == ["overloaded"] and worker.unavailable_after == 3
    assert config.limits.unavailable_retries == 1 and config.limits.unavailable_backoff_s == [0, 1]


def test_quota_config(data: dict, tmp_path: Path) -> None:
    data["workers"] = {"custom": {"type": "codex", **data.pop("codex"),
                                  "quota_patterns": ["budget used"], "quota_after": 5,
                                  "quota_builtin_patterns": False}}
    data["profiles"]["default"]["worker"] = "custom"
    data["limits"] = {"quota_default_wait_min": 7, "quota_margin_s": 0, "quota_max_wait_h": 3}
    config = parse_config(data, tmp_path / "orch.yaml")
    worker = config.workers["custom"]
    assert isinstance(worker, CodexConfig)
    assert worker.quota_patterns == ["budget used"] and worker.quota_after == 5 and not worker.quota_builtin_patterns
    assert config.limits.quota_default_wait_min == 7
    assert config.limits.quota_margin_s == 0 and config.limits.quota_max_wait_h == 3


@pytest.mark.parametrize(("field", "value"), [
    ("quota_patterns", ["("]), ("quota_patterns", "invalid list"),
    ("quota_after", 0), ("quota_after", True), ("quota_builtin_patterns", "false"),
])
def test_invalid_quota_config(data: dict, tmp_path: Path, field: str, value: Any) -> None:
    data["workers"] = {"custom": {"type": "codex", **data.pop("codex"), field: value}}
    data["profiles"]["default"]["worker"] = "custom"
    with pytest.raises(ConfigError, match=rf"workers\.custom\.{field}"):
        parse_config(data, tmp_path / "orch.yaml")


def test_sandbox_config(data: dict, tmp_path: Path) -> None:
    settings = {
        "sandbox_preflight": False, "sandbox_preflight_cmd": ["probe", "--flag"],
        "sandbox_repair_hint": "Repair this worker", "sandbox_error_patterns": [r"setup failed: \d+"],
    }
    data["workers"] = {"named": {"type": "codex", **data.pop("codex"), **settings}}
    for profile in data["profiles"].values():
        profile["worker"] = "named"
    worker = parse_config(data, tmp_path / "orch.yaml").workers["named"]
    assert all(getattr(worker, key) == value for key, value in settings.items())


@pytest.mark.parametrize(("field", "value"), [
    ("sandbox_preflight", "false"),
    ("sandbox_preflight_cmd", []),
    ("sandbox_preflight_cmd", [False]),
    ("sandbox_repair_hint", ["repair"]),
    ("sandbox_error_patterns", ["("]),
])
def test_invalid_sandbox_config(data: dict, tmp_path: Path, field: str, value: Any) -> None:
    data["workers"] = {"codex": {"type": "codex", **data.pop("codex"), field: value}}
    with pytest.raises(ConfigError, match=rf"orch\.yaml.*workers\.codex\.{field}"):
        parse_config(data, tmp_path / "orch.yaml")


@pytest.mark.parametrize(("field", "value"), [
    ("unavailable_after", -1), ("unavailable_after", 0), ("unavailable_after", True),
    ("unavailable_patterns", ["("]), ("unavailable_patterns", [10]), ("unavailable_patterns", "busy"),
])
def test_invalid_worker_unavailable_config(data: dict, tmp_path: Path, field: str, value: Any) -> None:
    data["workers"] = {"codex": {"type": "codex", **data.pop("codex"), field: value}}
    with pytest.raises(ConfigError, match=rf"orch\.yaml.*workers\.codex\.{field}"):
        parse_config(data, tmp_path / "orch.yaml")


@pytest.mark.parametrize("value", [[], [-1], [True], [0.5], "0", None])
def test_invalid_unavailable_backoff(data: dict, tmp_path: Path, value: Any) -> None:
    data["limits"] = {"unavailable_backoff_s": value}
    with pytest.raises(ConfigError, match=r"orch\.yaml.*limits\.unavailable_backoff_s"):
        parse_config(data, tmp_path / "orch.yaml")


def test_routing_and_lookup(data: dict, tmp_path: Path) -> None:
    data["profiles"].update({name: {"model": "model", "effort": "low"} for name in ("quick", "deep", "review")})
    data["routing"] = {
        "rules": [{"tags": ["rename", "shared"], "use": "quick"}, {"tags": ["shared"], "use": "deep"}],
        "default": "default", "escalate": {"ladder": ["quick", "default", "deep"]},
    }
    config = parse_config(data, tmp_path / "orch.yaml")
    assert resolve_profile(config, ["shared"], "review").name == "review"
    assert resolve_profile(config, ["unmatched", "shared"]).name == "quick"
    assert resolve_profile(config, ["other"]).name == "default"
    assert escalate(config, "quick") == "default"
    assert escalate(config, "default") == "deep"
    assert escalate(config, "deep") is None
    assert escalate(config, "review") is None
    for lookup in (lambda: config.profile("missing"), lambda: config.project("missing"),
                   lambda: resolve_profile(config, [], "missing")):
        with pytest.raises(ConfigError, match="missing"):
            lookup()


@pytest.mark.parametrize("text", ["[broken", "[]", "", "version: 1"])
def test_bad_file(tmp_path: Path, text: str) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match="bad.yaml"):
        load_config(path)


def test_bom_and_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "orch.yaml"
    with pytest.raises(ConfigError, match="orch.yaml"):
        load_config(path)
    path.write_text('\ufeffversion: 1\ncodex: {wrapper: wrapper.cmd}\nprofiles: {default: {model: model, effort: low}}', encoding="utf-8")
    assert load_config(path).codex.wrapper == Path("wrapper.cmd")


def test_load_config_retries_permission_error(tmp_path: Path) -> None:
    path = tmp_path / "orch.yaml"
    text = "version: 1\ncodex: {wrapper: wrapper.cmd}\nprofiles: {default: {model: model, effort: low}}"
    with patch.object(Path, "read_text", side_effect=[PermissionError(), text]):
        assert load_config(path).codex.wrapper == Path("wrapper.cmd")


@pytest.mark.parametrize("location", [
    "", "server", "codex", "profiles.default", "routing", "routing.rules[0]",
    "routing.escalate", "limits", "projects.demo", "projects.demo.build",
    "projects.demo.tests[0]", "projects.demo.tests[0].pass_if",
])
def test_unknown_keys_in_every_mapping(project_data: dict, tmp_path: Path, location: str) -> None:
    project_data.update(server={}, limits={}, routing={
        "rules": [{"tags": [], "use": "default"}], "escalate": {},
    })
    project_data["projects"]["demo"].update(
        build={"cmd": "build"}, tests=[{"name": "smoke", "cmd": "test", "pass_if": {}}],
    )
    target = project_data
    for part in location.split(".") if location else []:
        target = target[part[:-3]][0] if part.endswith("[0]") else target[part]
    target["timeout_secs"] = 120
    source = tmp_path / "typo.yaml"
    with pytest.raises(ConfigError) as error:
        parse_config(project_data, source)
    field = f"{location}.timeout_secs" if location else "timeout_secs"
    assert str(error.value) == f"{source}: {field} is an unknown key"


def test_null_sections_load_with_defaults(tmp_path: Path) -> None:
    path = tmp_path / "null.yaml"
    path.write_text('''version: 1
codex:
  wrapper: wrapper.cmd
  common_args:
profiles:
  default: {model: model, effort: low}
server:
limits:
routing:
ab_set:
projects:
  demo:
    repo: repo
    base_branch: main
    worktree_root: wt
    build:
    tests:
''', encoding="utf-8")
    config = load_config(path)
    assert (config.server.host, config.server.port) == ("127.0.0.1", 8765)
    assert config.server.data_dir == tmp_path / ".orch"
    assert config.limits == Limits()
    assert config.limits.auto_recover_driver == 1
    assert config.codex.common_args == [] and config.ab_set == []
    assert config.routing.default == "default" and config.routing.rules == []
    assert config.project("demo").tests == []
    assert config.project("demo").build is None


def test_null_nested_sections(project_data: dict, tmp_path: Path) -> None:
    project_data["routing"] = {"rules": None, "escalate": None}
    project_data["projects"]["demo"]["tests"] = [{"name": "smoke", "cmd": "test", "pass_if": None}]
    config = parse_config(project_data, tmp_path / "orch.yaml")
    assert config.routing.rules == [] and config.routing.ladder == []
    assert config.routing.escalate_after_fix_rounds == 2
    assert config.project("demo").tests[0].pass_if.no_crash
    assert config.project("demo").tests[0].pass_if.log_forbid == []
    project_data["projects"] = None
    assert parse_config(project_data, tmp_path / "orch.yaml").projects == {}


@pytest.mark.parametrize(("section", "message"), [
    ("codex", "codex.wrapper"), ("profiles", "at least one profile"),
])
def test_null_required_sections_still_require_fields(data: dict, tmp_path: Path, section: str, message: str) -> None:
    data[section] = None
    with pytest.raises(ConfigError, match=message):
        parse_config(data, tmp_path / "orch.yaml")


@pytest.mark.parametrize("mode", ["auto", "orchestrator", "agent+verify", "invalid"])
def test_validation_config(data: dict, tmp_path: Path, mode: str) -> None:
    data["projects"] = {"demo": {"repo": ".", "base_branch": "main", "worktree_root": "wt",
                                  "validation": mode, "artifact_paths": ["**/*.obj"]}}
    if mode == "invalid":
        with pytest.raises(ConfigError, match="projects.demo.validation"):
            parse_config(data, tmp_path / "orch.yaml")
    else:
        project = parse_config(data, tmp_path / "orch.yaml").project("demo")
        assert project.validation == mode and project.artifact_paths == ["**/*.obj"]


@pytest.mark.parametrize("limit", [None, 1, 3, 0, -1, True, 1.5, "2"])
def test_project_concurrency(project_data: dict, tmp_path: Path, limit: object) -> None:
    project_data["projects"]["demo"].update(max_parallel_tasks=limit, exclusive_tests=True)
    if limit is None or type(limit) is int and limit >= 1:
        project = parse_config(project_data, tmp_path / "orch.yaml").project("demo")
        assert project.max_parallel_tasks == limit and project.exclusive_tests
    else:
        with pytest.raises(ConfigError, match="projects.demo.max_parallel_tasks"):
            parse_config(project_data, tmp_path / "orch.yaml")


def test_exclusive_tests_config(project_data: dict, tmp_path: Path) -> None:
    project = parse_config(project_data, tmp_path / "orch.yaml").project("demo")
    assert project.max_parallel_tasks is None and not project.exclusive_tests
    project_data["projects"]["demo"]["exclusive_tests"] = "true"
    with pytest.raises(ConfigError, match="projects.demo.exclusive_tests"):
        parse_config(project_data, tmp_path / "orch.yaml")


def test_config_doc_can_disable_failure_limit(tmp_path: Path) -> None:
    pytest.importorskip("ruamel.yaml")
    from orch.config_doc import ConfigDoc

    path = tmp_path / "orch.yaml"
    doc = ConfigDoc(path, b"version: 1\n")
    doc.set(("autopilot", "max_failures"), None)
    saved = ConfigDoc(path, doc.render().encode("utf-8"))
    assert saved.get(("autopilot", "max_failures"), 3) is None


def test_autopilot_settings(data: dict, tmp_path: Path) -> None:
    path = tmp_path / "orch.yaml"
    defaults = parse_config(data, path).autopilot
    assert vars(defaults) == dict(max_tasks=None, worker_token_budget=3_000_000,
                                 planner_token_budget=2_000_000, planner_cost_budget_usd=None,
                                 max_failures=3, poll_interval_s=10, auto_restart=1)
    data["autopilot"] = dict(max_tasks=None, max_failures=None)
    unlimited = parse_config(data, path).autopilot
    assert unlimited.max_tasks is unlimited.max_failures is None
    data["autopilot"] = dict(max_tasks=2, worker_token_budget=500, planner_token_budget=200,
                             planner_cost_budget_usd=1.25, max_failures=2, poll_interval_s=1, auto_restart=0)
    assert vars(parse_config(data, path).autopilot) == data["autopilot"]


@pytest.mark.parametrize("key,value", [
    ("max_tasks", True), ("worker_token_budget", 0), ("planner_token_budget", 5.5),
    ("max_failures", -1), ("poll_interval_s", "2"), ("planner_cost_budget_usd", False),
    ("planner_cost_budget_usd", 0), ("planner_cost_budget_usd", float("nan")),
    ("planner_cost_budget_usd", float("inf")), ("auto_restart", -1), ("auto_restart", True),
])
def test_autopilot_invalid(data: dict, tmp_path: Path, key: str, value: Any) -> None:
    data["autopilot"] = {key: value}
    with pytest.raises(ConfigError, match=r"autopilot\." + key):
        parse_config(data, tmp_path / "orch.yaml")



def test_antigravity_worker_config(data: dict, tmp_path: Path) -> None:
    del data["codex"]
    data["workers"] = {"agy": {"type": "antigravity"}}
    data["profiles"]["default"]["worker"] = "agy"
    config = parse_config(data, tmp_path / "orch.yaml")
    worker_cfg = config.workers["agy"]
    assert isinstance(worker_cfg, AntigravityConfig)
    assert (worker_cfg.executable, worker_cfg.mode, worker_cfg.sandbox) == ("agy", "accept-edits", True)
    worker = get_worker(config, config.profile("default"))
    assert worker.name == "agy" and worker.type == "antigravity"

    data["workers"]["agy"] = {"type": "antigravity", "executable": "bin/agy.cmd", "mode": "auto", "sandbox": False}
    custom = parse_config(data, tmp_path / "orch.yaml").workers["agy"]
    assert isinstance(custom, AntigravityConfig)
    assert custom.executable == str(tmp_path / "bin/agy.cmd")
    assert custom.mode == "auto" and custom.sandbox is False


@pytest.mark.parametrize("worker,field", [
    ({"type": "antigravity", "mode": "bad"}, "mode"),
    ({"type": "antigravity", "sandbox": "yes"}, "sandbox"),
    ({"type": "antigravity", "wrapper": "agy"}, "wrapper"),
])
def test_antigravity_worker_validation(data: dict, tmp_path: Path, worker: dict, field: str) -> None:
    data["workers"] = {"test": worker}
    with pytest.raises(ConfigError, match=f"workers.test.{field}"):
        parse_config(data, tmp_path / "orch.yaml")


def test_prepare(project_data: dict, tmp_path: Path) -> None:
    source = tmp_path / "orch.yaml"
    demo = project_data["projects"]["demo"]
    assert parse_config(project_data, source).project("demo").prepare == []
    demo["prepare"] = [{"cmd": "{python} demo.py"}, {"cmd": "{python} install.py", "cwd": "src",
                                                       "timeout_sec": 42, "inputs": ["src/demo.lock"]}]
    assert parse_config(project_data, source).project("demo").prepare == [
        PrepareSpec("{python} demo.py"), PrepareSpec("{python} install.py", "src", 42, ["src/demo.lock"]),
    ]
    demo["isolation"] = "in-place"
    with pytest.raises(ConfigError, match="projects.demo.prepare.*worktree"):
        parse_config(project_data, source)


@pytest.mark.parametrize("value", [None, 1, [1], [""], ["."], ["/demo"], ["C:/demo"], [r"..\demo"],
                                   ["src/../demo"], ["*.txt"], ["demo?"], ["demo[0]"]])
def test_prepare_inputs(project_data: dict, tmp_path: Path, value: object) -> None:
    project_data["projects"]["demo"]["prepare"] = [{"cmd": "{python} demo.py", "inputs": value}]
    with pytest.raises(ConfigError, match=r"projects.demo.prepare\[0\].inputs"):
        parse_config(project_data, tmp_path / "orch.yaml")


@pytest.mark.parametrize("settings", [{}, {"model": "demo"}, {"effort": "high"}])
def test_optional_profile_settings(data: dict, tmp_path: Path, settings: dict[str, str]) -> None:
    data["profiles"]["default"] = settings
    profile = parse_config(data, tmp_path / "orch.yaml").profile("default")
    assert profile.model == settings.get("model") and profile.effort == settings.get("effort")
    assert profile.model_label == settings.get("model", "default")
    assert profile.effort_label == settings.get("effort", "default")
