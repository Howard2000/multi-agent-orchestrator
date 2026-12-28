"""Guide states derived from saved setup and doctor data, without running probes."""

from dataclasses import asdict
from functools import cache
import json
from pathlib import Path
import re
import shlex
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from orch import cli, doctor, guide, home, onboarding
from orch.config import Config, load_config


def demo(tmp_path: Path, **settings: Any) -> Config:
    repo = tmp_path / "demo"
    repo.mkdir()
    path = home.create_home_config()
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["projects"] = {"demo": dict(repo=str(repo), base_branch="main", planning_dir="projects/demo",
                                     worktree_root="wt", **settings)}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_config(path)


def save_report(config: Config, **results: str) -> Path:
    project = config.project("demo")
    onboarding.record_approval(config, project)
    statuses = {"repo": "ok", "worktree": "ok", **results}
    checks = [doctor.Check(key, status, f"hint from {key}") for key, status in statuses.items()]
    report = doctor.DoctorReport("demo", "", "", "", None, checks, {}, [],
                                 covered=onboarding.values(project), with_build=True)
    path = doctor.capabilities_path(config, "demo")
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(asdict(report)), encoding="utf-8-sig")
    return path


@cache
def parse_command(command: str) -> str:
    args = cli._parse_args(shlex.split(command))
    assert args.command != "merge"
    if args.command == "approve":
        assert args.setup
    if args.command == "autopilot":
        assert args.autopilot_command == "status"
    return args.command


def expect(page: dict[str, Any], state: str) -> str:
    assert page["state"] == state
    text = page["text"]
    assert 0 < len(text) <= 6000
    for command in re.findall(r"`orch ([^`]+)`", text):
        if parse_command(command) == "approve":
            assert f"only the person may run `orch {command}`" in text
    return text


def test_unregistered() -> None:
    with patch.object(guide, "git", return_value=""):
        assert "Git projects only" in expect(guide.current(None), "no_git")
    with patch.object(guide, "git", return_value="demo"):
        text = expect(guide.current(None), "not_registered")
        assert text.index("Ask the person") < text.index("orch init") and "--name" in text


def test_multiple_matches(tmp_path: Path) -> None:
    config = demo(tmp_path)
    with patch.object(home, "matching_projects", return_value=["demo", "cpp-app"]):
        text = expect(guide.current(config), "ambiguous")
        assert "orch init" not in text


def test_propose_and_approve(tmp_path: Path) -> None:
    config = demo(tmp_path)
    project = config.project("demo")
    (project.repo / "pyproject.toml").touch()
    (project.repo / "uv.lock").touch()
    page = guide.for_project(config, project)
    text = expect(page, "needs_proposal")
    assert page["guesses"][0]["system"] == "python" and "uv run pytest -q" in text
    assert "five" in text and "recommendation" in text and "orch propose FILE" in text
    assert not project.planning_dir.exists()
    example = text.split("    base_branch:", 1)[1].split("\n\n", 1)[0]
    file = tmp_path / "demo.yaml"
    file.write_text("    base_branch:" + example, encoding="utf-8")
    onboarding.propose(config, project.name, file)
    page = guide.for_project(config, project)
    text = expect(page, "needs_approval")
    assert page["pending"] and "orch request-approval setup demo" in text
    assert "orch approve --setup demo" in text and "600" in text
    assert onboarding.review(config.path, project.name).apply()
    current = load_config(config.path)
    assert "orch doctor" in expect(guide.for_project(current, current.project("demo")), "needs_doctor")
    expect(guide.for_project(config, project), "stale_config")


def test_pending_and_changed_override_saved_success(tmp_path: Path) -> None:
    config = demo(tmp_path)
    project = config.project("demo")
    save_report(config)
    text = expect(guide.for_project(config, project), "ready")
    assert "orch handoff" in text and "orch submit" in text and "orch wait" in text and "small" in text
    assert "orch review" in text and "orch request-approval task" in text
    file = tmp_path / "demo.yaml"
    file.write_text("checks: []", encoding="utf-8")
    onboarding.propose(config, project.name, file)
    expect(guide.for_project(config, project), "needs_approval")
    assert onboarding.review(config.path, project.name).apply()
    data = yaml.safe_load(config.path.read_text(encoding="utf-8"))
    data["projects"]["demo"]["checks"] = [dict(name="unit", cmd="demo")]
    config.path.write_text(yaml.safe_dump(data), encoding="utf-8")
    config = load_config(config.path)
    page = guide.for_project(config, config.project("demo"))
    expect(page, "needs_approval")
    assert page["pending"] is False


@pytest.mark.parametrize("key,value", [
    ("covered", {"checks": []}), ("with_build", False), ("project", "cpp-app"), ("checks", []),
])
def test_unusable_report(tmp_path: Path, key: str, value: object) -> None:
    config = demo(tmp_path)
    path = save_report(config)
    report = json.loads(path.read_text(encoding="utf-8-sig"))
    report[key] = value
    path.write_text(json.dumps(report), encoding="utf-8")
    expect(guide.for_project(config, config.project("demo")), "needs_doctor")


def test_command_tails_survive_long_output(tmp_path: Path) -> None:
    config = demo(tmp_path, checks=[dict(name="unit", cmd="demo")])
    path = save_report(config, sandbox_checks="fail", host_checks="fail")
    report = json.loads(path.read_text(encoding="utf-8-sig"))
    report["failed_commands"] = {key: {"unit": "x" * 10000 + key + " end"}
                                 for key in ("sandbox_checks", "host_checks")}
    path.write_text(json.dumps(report), encoding="utf-8")
    text = expect(guide.for_project(config, config.project("demo")), "verification_failed")
    for key in report["failed_commands"]:
        assert f"{key} / unit" in text and f"{key} end" in text


@pytest.mark.parametrize("settings,results", [
    (dict(checks=[]), {}),
    (dict(checks=[dict(name="slow", cmd="demo", run="requested")]),
     dict(sandbox_checks="skip", host_checks="skip")),
    (dict(checks=[dict(name="unit", cmd="demo")]), dict(sandbox_checks="fail", host_checks="ok")),
    (dict(checks=[dict(name="unit", cmd="demo")]), dict(sandbox_checks="ok", host_checks="skip")),
    (dict(build=dict(cmd="demo")), dict(sandbox_build="fail", host_build="ok")),
    (dict(prepare=[dict(cmd="demo")]), dict(prepare="ok")),
])
def test_usable_projects(tmp_path: Path, settings: dict, results: dict) -> None:
    config = demo(tmp_path, **settings)
    save_report(config, **results)
    text = expect(guide.for_project(config, config.project("demo")), "ready")
    assert "tests not tried yet" not in text


@pytest.mark.parametrize("build,sandbox,host,tests,state", [
    (None, "skip", "skip", "skip", "ready"),
    (dict(cmd="demo"), "fail", "ok", "skip", "ready"),
    (dict(cmd="demo"), "ok", "skip", "ok", "ready"),
    (dict(cmd="demo"), "ok", "skip", "fail", "ready"),
    (dict(cmd="demo"), "fail", "fail", "skip", "verification_failed"),
])
def test_legacy_tests(tmp_path: Path, build: dict | None, sandbox: str, host: str, tests: str, state: str) -> None:
    config = demo(tmp_path, build=build, tests=[dict(name="unit", cmd="demo")])
    save_report(config, sandbox_build=sandbox, host_build=host, sandbox_tests=tests)
    page = guide.for_project(config, config.project("demo"))
    text = expect(page, state)
    if state == "verification_failed":
        assert set(page["failures"]) == {"sandbox_build", "host_build"}
        return
    assert ("tests not tried yet" in text) == (tests == "skip")
    assert page["tests_not_tried"] == (tests == "skip")
    assert bool(page["sandbox_test_failures"]) == (tests == "fail")
    if tests == "fail":
        assert "Tests failed in the sandbox" in text and "Doctor did not try them on the host" in text
        assert "The first task runs them outside the sandbox" in text
        assert page["test_note"] in text and "orch submit FILE" in text
        assert "hint from sandbox_tests" in text


def test_sandbox_test_note_keeps_workflow_and_failure_tail(tmp_path: Path) -> None:
    config = demo(tmp_path, build=dict(cmd="demo"), tests=[dict(name="unit", cmd="demo")])
    path = save_report(config, sandbox_build="ok", host_build="skip", sandbox_tests="fail")
    report = json.loads(path.read_text(encoding="utf-8-sig"))
    report["failed_commands"] = {"sandbox_tests": {"unit": "x" * 10000 + "\naccess denied"}}
    path.write_text(json.dumps(report), encoding="utf-8")
    page = guide.for_project(config, config.project("demo"))
    text = expect(page, "ready")
    assert page["sandbox_test_failures"]["sandbox_tests / unit"].endswith("access denied")
    assert "sandbox_tests / unit" in text and r"\naccess denied" in text
    assert "tests not tried yet" not in text and "orch reopen T-1" in text


@pytest.mark.parametrize("settings,failures", [
    ({}, ["repo"]), ({}, ["worktree"]),
    (dict(prepare=[dict(cmd="demo")]), ["prepare"]),
    (dict(checks=[dict(name="unit", cmd="demo")]), ["sandbox_checks", "host_checks"]),
    (dict(build=dict(cmd="demo")), ["sandbox_build", "host_build"]),
])
def test_failed_project(tmp_path: Path, settings: dict, failures: list[str]) -> None:
    config = demo(tmp_path, **settings)
    path = save_report(config, **dict.fromkeys(failures, "fail"))
    report = json.loads(path.read_text(encoding="utf-8-sig"))
    for item in report["checks"]:
        item["detail"] = "x" * 10000 + item["detail"]
    path.write_text(json.dumps(report), encoding="utf-8")
    text = expect(guide.for_project(config, config.project("demo")), "verification_failed")
    assert all(f"hint from {key}" in text for key in failures)
    assert "orch propose FILE" in text


@pytest.mark.parametrize("key", ["sandbox", "sandbox_write", "worker_version"])
def test_environment_problem(tmp_path: Path, key: str) -> None:
    config = demo(tmp_path, checks=[dict(name="unit", cmd="demo")])
    save_report(config, sandbox_checks="skip", host_checks="ok", **{key: "fail"})
    text = expect(guide.for_project(config, config.project("demo")), "environment_failed")
    assert f"hint from {key}" in text and "orch doctor" in text
    assert "orch propose" not in text
