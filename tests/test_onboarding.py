"""Offline setup review and approval boundaries."""

from dataclasses import asdict, replace
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest
import yaml

from orch import cli, home, onboarding, pipeline
from orch.config import CheckSpec, Config, ConfigError, PrepareSpec, load_config
from orch.doctor import Check, DoctorReport, capabilities_path
from orch.worktree import git
from test_pipeline import PipelineEnv, pipeline_env


@pytest.fixture
def demo(tmp_path: Path) -> Config:
    path = home.create_home_config()
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["projects"] = {"demo": dict(repo=str(tmp_path / "demo"), base_branch="main",
                                     planning_dir="projects/demo", worktree_root="wt")}
    path.write_text("# keep this\n" + yaml.safe_dump(data, sort_keys=False), encoding="utf-8-sig")
    return load_config(path)


@pytest.mark.parametrize("core", [False, True])
def test_init_and_submit(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch, core: bool,
                         capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    if core:
        monkeypatch.setitem(sys.modules, "ruamel.yaml", None)
    monkeypatch.delenv("ORCH_CONFIG", raising=False)
    repo = env.config.project("demo").repo.rename(env.root / "demo")
    monkeypatch.chdir(repo)
    assert cli.main(["init"]) == 0
    registered = capsys.readouterr().out
    assert cli.main(["guide"]) == 0
    instructions = capsys.readouterr().out
    assert "orch propose FILE" in instructions and registered.endswith(instructions)
    path = home.home_config_path()
    original = path.read_bytes()
    assert cli.main(["init"]) == 0
    assert cli.main(["init", "--name", "cpp-app"]) == 2
    assert path.read_bytes() == original
    config = load_config(path)
    project = config.project("demo")
    assert project.repo == repo and project.base_branch == "main"
    assert project.standing_rules and project.standing_rules.exists()
    assert project.plan_path.exists()
    with pytest.raises(ConfigError, match="commands_not_approved"):
        pipeline.start_task(config, env.spec, env.store)
    proposal = env.root / "setup.yaml"
    proposal.write_text("checks: [{name: types, cmd: demo, source: README}]", encoding="utf-8")
    with monkeypatch.context() as block:
        block.setattr(subprocess, "Popen", Mock(side_effect=AssertionError("started process")))
        assert cli.main(["propose", str(proposal)]) == 0
    proposed = capsys.readouterr().out
    assert cli.main(["guide"]) == 0
    instructions = capsys.readouterr().out
    assert "orch request-approval setup demo" in instructions and proposed.endswith(instructions)
    answer = Mock(return_value="demo")
    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)
    monkeypatch.setattr("builtins.input", answer)

    def save_report(config: Config, name: str, *, build: bool) -> DoctorReport:
        checks = [Check(key, "ok", "") for key in ("repo", "worktree", "host_checks")]
        report = DoctorReport(name, "", "", "", None, checks, {}, [],
                              covered=onboarding.values(config.project(name)), with_build=build)
        path = capabilities_path(config, name)
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(asdict(report)), encoding="utf-8")
        return report

    doctor = Mock(side_effect=save_report)
    monkeypatch.setattr(cli, "run_doctor", doctor)
    assert cli.main(["approve", "--setup"]) == 0
    answer.assert_called_once()
    doctor.assert_called_once_with(load_config(path), "demo", build=True)
    capsys.readouterr()
    assert cli.main(["guide", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ready"
    assert pipeline.start_task(load_config(path), env.spec, env.store).id == "T1"
    assert git(["status", "--porcelain"], repo) == ""
    other = env.root / "cpp-app"
    other.mkdir()
    git(["init"], other)
    monkeypatch.chdir(other)
    assert cli.main(["init", "--name", "demo"]) == 2


@pytest.mark.parametrize("bad", [
    "", "null", "[]", "{}", "{", "checks: []\nchecks: []", "checks: null", "checks: [{}]",
    "prepare: cmd", "prepare: [demo]", "prepare: [{cmd: demo}]",
    "prepare: [{cmd: demo, source: 'guess: '}]",
    "prepare: [{cmd: demo, inputs: ['../file'], source: README}]",
    "prepare: [{cmd: demo, timeout_sec: false, source: README}]",
    "checks: [{name: types, cmd: demo}]", "checks: [{name: types, cmd: demo, source: ' '}]",
    "checks: [{name: types, cmd: demo, source: README, run: sometimes}]",
    "checks: [{name: types, cmd: demo, source: README, extra: yes}]",
    "checks: [{name: types, cmd: demo, source: README, pass_if: {extra: yes}}]",
    "checks: [{name: a, cmd: demo, source: README}, {name: a, cmd: demo, source: README}]",
    "forbidden_paths: [vendor]", "forbidden_paths: [{path: vendor}]",
    "forbidden_paths: [{path: vendor, source: README, cmd: demo}]",
    "decisions: null", "checks: []\ndecisions: [demo]", "decisions: [{question: q}]",
    "decisions: [{question: q, answer: a, cmd: demo}]", "artifact_paths: null",
    "base_branch: false", "sandbox: off", "max_changed_files: 0",
    *[f"{key}: demo" for key in ("repo", "workers", "planner", "server", "approvals", "profiles",
                                 "isolation", "planning_dir", "build", "tests", "exclusive_tests")],
])
def test_invalid_proposal(demo: Config, bad: str) -> None:
    file = demo.path.with_name("setup.yaml")
    file.write_text(bad, encoding="utf-8")
    with pytest.raises(ConfigError):
        onboarding.propose(demo, "demo", file)
    assert not (demo.project("demo").planning_dir / "proposal.yaml").exists()


def test_approval_and_manual_edits(demo: Config) -> None:
    file = demo.path.with_name("demo.yaml")
    file.write_text("""prepare:
  - {cmd: npm ci, source: lock, inputs: [package-lock.json]}
checks:
  - {name: types, cmd: demo, source: README, run: requested}
forbidden_paths:
  - {path: 'vendor/**', source: README}
artifact_paths: [build]
sandbox: read-only
max_changed_files: 3
base_branch: trunk
""", encoding="utf-8")
    original = demo.path.read_bytes()
    assert "package-lock.json" in str(onboarding.propose(demo, "demo", file))
    assert demo.path.read_bytes() == original
    cap = capabilities_path(demo, "demo")
    cap.parent.mkdir()
    cap.touch()
    review = onboarding.review(demo.path, "demo")
    assert review.apply()
    assert not cap.exists()
    project = load_config(demo.path).project("demo")
    assert project.prepare == [PrepareSpec("npm ci", inputs=["package-lock.json"])]
    assert project.checks == [CheckSpec("types", "demo", run="requested")]
    assert project.forbidden_paths == ["vendor/**"] and project.artifact_paths == ["build"]
    assert (project.sandbox, project.max_changed_files, project.base_branch) == ("read-only", 3, "trunk")
    assert demo.path.read_bytes().startswith(b"\xef\xbb\xbf# keep this")
    assert "source:" not in demo.path.read_text(encoding="utf-8")
    assert (project.planning_dir / "proposal-approved.yaml").read_bytes() == file.read_bytes()
    assert not (project.planning_dir / "proposal.yaml").exists()
    path = project.planning_dir / "approved.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["checks"][0]["timeout_sec"] == 600
    del saved["checks"][0]["retry"]
    del saved["checks"][0]["pass_if"]["no_crash"]
    path.write_text(json.dumps(saved), encoding="utf-8")
    onboarding.require_approved(load_config(demo.path), project)
    assert project.checks
    project.checks[0].retry = 1
    with pytest.raises(ConfigError, match="checks"):
        onboarding.require_approved(demo, project)
    demo.path.write_text(demo.path.read_text(encoding="utf-8").replace("npm ci", "manual install"), encoding="utf-8")
    file.write_text("max_changed_files: 10", encoding="utf-8")
    onboarding.propose(demo, "demo", file)
    later = onboarding.review(demo.path, "demo")
    assert "npm ci" in later.summary and "manual install" in later.summary and "10" in later.summary


def test_all_covered_fields(demo: Config) -> None:
    project = demo.project("demo")
    onboarding.record_approval(demo, project)
    demo.profiles["default"] = replace(demo.profiles["default"], model="demo")
    onboarding.require_approved(demo, replace(project, validation="orchestrator"))
    changes = dict(repo=str(project.repo.parent), prepare=[dict(cmd="demo")], checks=[dict(name="types", cmd="demo")],
                   build=dict(cmd="demo"), tests=[dict(name="types", cmd="demo")], exclusive_tests=True,
                   sandbox="danger-full-access", isolation="in-place", forbidden_paths=["vendor"],
                   artifact_paths=["build"], max_changed_files=1)
    original = demo.path.read_text(encoding="utf-8-sig")
    for key, value in changes.items():
        data = yaml.safe_load(original)
        data["projects"]["demo"][key] = value
        demo.path.write_text(yaml.safe_dump(data), encoding="utf-8")
        changed = load_config(demo.path)
        with pytest.raises(ConfigError, match=f"commands_not_approved.*{key}.*orch approve --setup demo"):
            onboarding.require_approved(changed, changed.project("demo"))


@pytest.mark.parametrize("target", ["config", "proposal"])
def test_reconfirm(demo: Config, monkeypatch: pytest.MonkeyPatch, target: str) -> None:
    file = demo.path.with_name("demo.yaml")
    file.write_text("checks: [{name: types, cmd: demo, source: README}]", encoding="utf-8")
    onboarding.propose(demo, "demo", file)
    directory = demo.project("demo").planning_dir
    calls = []

    def answer(prompt: str) -> str:
        calls.append(prompt)
        if len(calls) == 1:
            if target == "proposal":
                file.write_text("checks: [{name: types, cmd: changed, source: README}]", encoding="utf-8")
                onboarding.propose(demo, "demo", file)
            else:
                with demo.path.open("a", encoding="utf-8") as stream:
                    stream.write("    sandbox: danger-full-access\n")
            return "demo"
        return ""

    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)
    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(cli, "run_doctor", Mock(side_effect=AssertionError("ran doctor")))
    assert cli.main(["--config", str(demo.path), "approve", "--setup", "demo"]) == 2
    assert len(calls) == 2
    assert not (directory / "approved.json").exists() and (directory / "proposal.yaml").exists()


@pytest.mark.parametrize("core", [False, True])
def test_inline_comment_and_legacy_commands(demo: Config, core: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if core:
        monkeypatch.setitem(sys.modules, "ruamel.yaml", None)
    source = demo.path.read_text(encoding="utf-8-sig").partition("projects:")[0]
    demo.path.write_text(source + "projects:\n  demo: {repo: demo, worktree_root: wt, base_branch: main, "
                         "build: {cmd: old}, tests: [], exclusive_tests: true} # keep inline\n", encoding="utf-8")
    demo = load_config(demo.path)
    onboarding.record_approval(demo, demo.project("demo"))
    file = demo.path.with_name("setup.yaml")
    file.write_text("checks: [{name: types, cmd: demo, source: README}]", encoding="utf-8")
    onboarding.propose(demo, "demo", file)
    review = onboarding.review(demo.path, "demo")
    assert "old" in review.summary and "types" in review.summary
    assert review.apply()
    assert "# keep inline" in demo.path.read_text(encoding="utf-8")
    assert load_config(demo.path).project("demo").checks == [CheckSpec("types", "demo")]


def test_shared_planning_directory(demo: Config) -> None:
    data = yaml.safe_load(demo.path.read_text(encoding="utf-8-sig"))
    data["projects"]["demo"].pop("planning_dir")
    data["projects"]["cpp-app"] = dict(repo="cpp-app", worktree_root="wt", base_branch="main")
    demo.path.write_text(yaml.safe_dump(data), encoding="utf-8")
    config = load_config(demo.path)
    assert config.project("demo").planning_dir == config.project("cpp-app").planning_dir
    proposal = demo.path.with_name("setup.yaml")
    proposal.write_text("checks: [{name: types, cmd: demo, source: README}]", encoding="utf-8")
    onboarding.propose(config, "demo", proposal)
    other = onboarding.review(config.path, "cpp-app")
    assert other.proposal is None and other.project.checks is None
    proposal.write_text("checks: [{name: unit, cmd: cpp-app, source: README}]", encoding="utf-8")
    onboarding.propose(config, "cpp-app", proposal)
    assert not other.apply()
    assert onboarding.review(config.path, "demo").apply()
    assert onboarding.review(config.path, "demo").proposal is None
    assert onboarding.review(config.path, "cpp-app").proposal == proposal.read_bytes()
    assert onboarding.review(config.path, "cpp-app").apply()
    saved = load_config(config.path)
    assert saved.project("demo").checks == [CheckSpec("types", "demo")]
    assert saved.project("cpp-app").checks == [CheckSpec("unit", "cpp-app")]
    for project in saved.projects.values():
        onboarding.require_approved(saved, project)
        directory = onboarding.setup_directory(saved, project)
        assert (directory / "proposal-approved.yaml").is_file()
        assert not (directory / "proposal.yaml").exists()


def test_pending_proposal_stays_with_original_project(demo: Config) -> None:
    file = demo.path.with_name("setup.yaml")
    file.write_text("checks: [{name: types, cmd: demo, source: README}]", encoding="utf-8")
    onboarding.propose(demo, "demo", file)
    data = yaml.safe_load(demo.path.read_text(encoding="utf-8-sig"))
    data["projects"]["cpp-app"] = data["projects"].pop("demo")
    demo.path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert onboarding.review(demo.path, "cpp-app").proposal is None


def test_outdated_process_cannot_use_old_settings(demo: Config) -> None:
    onboarding.record_approval(demo, demo.project("demo"))
    proposal = demo.path.with_name("setup.yaml")
    proposal.write_text("checks: [{name: types, cmd: demo, source: README}]", encoding="utf-8")
    onboarding.propose(demo, "demo", proposal)
    assert onboarding.review(demo.path, "demo").apply()
    with pytest.raises(onboarding.CommandsNotApproved, match="checks.*Restart the server.*resume") as error:
        onboarding.require_approved(demo, demo.project("demo"))
    assert error.value.stale_config and "orch approve --setup" not in str(error.value)
    current = load_config(demo.path)
    onboarding.require_approved(current, current.project("demo"))
