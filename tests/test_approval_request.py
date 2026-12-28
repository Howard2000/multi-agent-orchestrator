import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from orch import approval_request as requests, autopilot, cli, confirm, integration, ops, terminal
from orch.events import EventLog
from orch.states import State
from orch.worktree import git
from test_approve import invoke, ready, stopped
from test_autopilot import plan
from test_pipeline import PipelineEnv, pipeline_env


def record_path(command: list[str]) -> Path:
    return Path(os.fsdecode(bytes.fromhex(command[-1])))


@pytest.fixture
def window(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(terminal, "has_desktop", lambda: True)
    monkeypatch.setattr(terminal, "window_command", lambda command: (command, 0))
    monkeypatch.setattr(confirm, "_is_console", lambda stream: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "T1")
    launch = Mock(side_effect=lambda command, flags: cli.main(command[-2:]))
    monkeypatch.setattr(terminal, "open_window", launch)
    return launch


@pytest.mark.parametrize("result,code", [("approved", 0), ("declined", 3), ("failed", 2)])
def test_task_request(ready: tuple, window: Mock, result: str, code: int,
                      monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    env, record, _ = ready
    directory = env.config.server.data_dir / "approvals"
    directory.mkdir()
    (directory / "old.json").write_text("{}", encoding="utf-8")
    (directory / "old.tmp").touch()
    if result == "declined":
        monkeypatch.setattr("builtins.input", lambda prompt: "")
    if result == "failed":
        monkeypatch.setattr(ops, "approve", Mock(side_effect=ops.OpsError("task changed", 409)))
    assert invoke(env, "request-approval", "task", "T1", "--merge") == code
    window.assert_called_once()
    output = capsys.readouterr()
    assert output.out.startswith("Requested by a program")
    assert "This approves T1 in demo and merges it into main" in output.out
    assert result in (output.err if code else output.out)
    if result == "failed":
        assert "task changed" in output.err
    assert not list(directory.iterdir())
    if code == 0:
        assert env.store.load(record.id).state == State.MERGED
        event = record.events.read({"human"})[-1]
        assert event["requested"] is True and event["action"] == "approve"
    else:
        assert env.store.load(record.id).state == State.AWAITING_HUMAN
        assert not record.events.read({"human"})


def test_dependencies(stopped: PipelineEnv, window: Mock) -> None:
    assert invoke(stopped, "request-approval", "dependencies", "T1") == 0
    events = stopped.store.load("T1").events.read({"human"})
    approval, = [event for event in events if event["action"] == "accept_dependencies"]
    assert approval["requested"] is True


@pytest.mark.parametrize("action", ["start", "resume", "accept"])
def test_milestone(pipeline_env: PipelineEnv, action: str, window: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    plan(env)
    directory = autopilot.run_directory(env.config, "demo", "M1")
    monkeypatch.setattr("builtins.input", lambda prompt: "M1")
    if action == "accept":
        entry = integration.create(env.config, "demo", "M1", by="cli")
        git(["commit", "--allow-empty", "-m", "release"], Path(entry.worktree))
    else:
        monkeypatch.setattr(autopilot, "_preflight", Mock())
        if action == "resume":
            _, state, _ = autopilot._prepare(env.config, "demo", "M1", "start")
            state.status = "stopped"
            autopilot._save(directory, state)
        launch = Mock(return_value=(directory, SimpleNamespace(branch="dev/m1", pid=1)))
        monkeypatch.setattr(autopilot, "launch_background", launch)
    assert invoke(env, "request-approval", "milestone", action, "M1", "demo") == 0
    event = EventLog(directory / "events.jsonl", "M1").read({"human"})[-1]
    assert event["requested"] is True and event["action"] == action
    if action != "accept":
        assert launch.call_args.kwargs["resume"] == (action == "resume")


def test_timeout_while_answering(ready: tuple, window: Mock, monkeypatch: pytest.MonkeyPatch,
                                 capsys: pytest.CaptureFixture[str]) -> None:
    env, record, _ = ready
    clock = Mock(return_value=0)
    monkeypatch.setattr(requests, "time", SimpleNamespace(monotonic=clock))

    def late(prompt: str) -> str:
        clock.return_value = 601
        return record.id

    monkeypatch.setattr("builtins.input", late)
    assert invoke(env, "request-approval", "task", record.id) == 5
    assert "expired" in capsys.readouterr().out
    assert env.store.load(record.id).state == State.AWAITING_HUMAN
    assert not record.events.read({"human"})
    assert not list((env.config.server.data_dir / "approvals").iterdir())


def test_late_window(ready: tuple, window: Mock, capsys: pytest.CaptureFixture[str]) -> None:
    env, record, _ = ready
    window.side_effect = None
    assert invoke(env, "request-approval", "task", record.id, "--timeout", "0") == 5
    assert cli.main(window.call_args.args[0][-2:]) == 5
    assert "expired" in capsys.readouterr().out
    assert env.store.load(record.id).state == State.AWAITING_HUMAN
    assert not list((env.config.server.data_dir / "approvals").iterdir())


def test_registration_timeout(ready: tuple, window: Mock, monkeypatch: pytest.MonkeyPatch,
                              capsys: pytest.CaptureFixture[str]) -> None:
    env, _, _ = ready
    clock = Mock(return_value=0)
    monkeypatch.setattr(requests, "time", SimpleNamespace(monotonic=clock))
    window.side_effect = lambda *_: setattr(clock, "return_value", 31)
    assert invoke(env, "request-approval", "task", "T1") == 2
    assert "register" in capsys.readouterr().err
    assert not list((env.config.server.data_dir / "approvals").iterdir())


@pytest.mark.parametrize("closed", [False, True])
def test_wait_for_registered_process(ready: tuple, window: Mock, monkeypatch: pytest.MonkeyPatch,
                                     closed: bool) -> None:
    env, _, _ = ready

    def register(command: list[str], flags: int) -> Mock:
        path = record_path(command)
        data = requests._read(path)
        pid = os.getpid()
        data.update(pid=pid, pid_created=0 if closed else requests.process_created(pid))
        requests._write(path, data)

        def finish(delay: float) -> None:
            requests._write(path, dict(data, result="approved", message="done"))

        monkeypatch.setattr(requests, "time", SimpleNamespace(monotonic=requests.time.monotonic, sleep=finish))
        return Mock(poll=Mock(return_value=0))

    window.side_effect = register
    assert invoke(env, "request-approval", "task", "T1") == (3 if closed else 0)
    assert not list((env.config.server.data_dir / "approvals").iterdir())


def test_second_request(ready: tuple, window: Mock, capsys: pytest.CaptureFixture[str]) -> None:
    env, _, _ = ready

    def compete(command: list[str], flags: int) -> None:
        assert invoke(env, "request-approval", "task", "T1") == 2
        assert "already open: approve T1 --merge" in capsys.readouterr().err
        assert cli.main(command[-2:]) == 0

    window.side_effect = compete
    assert invoke(env, "request-approval", "task", "T1", "--merge") == 0
    window.assert_called_once()


def test_no_window_for_impossible_actions(ready: tuple, window: Mock, capsys: pytest.CaptureFixture[str]) -> None:
    env, record, _ = ready
    record.update(state="approved")
    for args in (["task", "T1"], ["dependencies", "T1"], ["milestone", "resume", "M1", "demo"],
                 ["milestone", "accept", "M1", "demo"], ["task", "T1; demo"]):
        assert invoke(env, "request-approval", *args) == 2
    assert "cannot approve state approved" in capsys.readouterr().err
    assert invoke(env, "request-approval", "setup", "demo") == 2
    assert "requires the home configuration" in capsys.readouterr().err
    window.assert_not_called()


def test_unusual_argument_is_data(pipeline_env: PipelineEnv, window: Mock) -> None:
    project = 'demo; new-tab "demo" & demo'
    goal = 'M.1; "demo"'
    command = ["autopilot", "resume", f"--goal={goal}", "--", project]

    def inspect(argv: list[str], flags: int) -> None:
        assert project not in " ".join(argv) and goal not in " ".join(argv)
        path = record_path(argv)
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["command"] == command
        parsed = cli._parse_args(data["command"])
        assert (parsed.project, parsed.goal) == (project, goal)
        requests._write(path, dict(data, result="declined", message="cancelled"))

    window.side_effect = inspect
    assert requests.request(pipeline_env.config, command, 10) == 3


@pytest.mark.parametrize("option", ["--yes", "--message=demo", "--mark-merged"])
def test_request_rejects_extra_options(window: Mock, option: str) -> None:
    with pytest.raises(SystemExit) as error:
        cli.main(["request-approval", "task", "T1", option])
    assert error.value.code == 2
    window.assert_not_called()


def test_driver_still_finishing(stopped: PipelineEnv, window: Mock, capsys: pytest.CaptureFixture[str]) -> None:
    stopped.store.load("T1").update(pid=os.getpid())
    assert invoke(stopped, "request-approval", "dependencies", "T1") == 2
    assert "still finishing" in capsys.readouterr().err
    window.assert_not_called()


def test_no_desktop(ready: tuple, window: Mock, monkeypatch: pytest.MonkeyPatch,
                    capsys: pytest.CaptureFixture[str]) -> None:
    env, _, _ = ready
    monkeypatch.setattr(terminal, "has_desktop", lambda: False)
    assert invoke(env, "request-approval", "task", "T1", "--merge") == 2
    assert "approve T1 --merge" in capsys.readouterr().err
    window.assert_not_called()


def test_setup_request(tmp_path: Path, window: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    from orch import home, onboarding
    from orch.config import load_config

    path = home.create_home_config()
    with path.open("a", encoding="utf-8") as stream:
        stream.write("projects:\n  demo: {repo: demo, worktree_root: wt, base_branch: main, planning_dir: projects/demo}\n")
    monkeypatch.setattr("builtins.input", lambda prompt: "demo")
    doctor = Mock(return_value=cli.DoctorReport("demo", "", "", "", None, [], {}, []))
    monkeypatch.setattr(cli, "run_doctor", doctor)
    assert cli.main(["--config", str(path), "request-approval", "setup", "demo"]) == 0
    window.assert_called_once()
    config = load_config(path)
    onboarding.require_approved(config, config.project("demo"))
    doctor.assert_called_once_with(config, "demo", build=True)
