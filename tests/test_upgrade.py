from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest

import orch
from orch import cli, programs, upgrade
from test_home import isolated


WHEEL = "https://example.invalid/orch-1.0.0-py3-none-any.whl"


def fake_release(monkeypatch: pytest.MonkeyPatch, *urls: str) -> None:
    data = {"assets": [{"browser_download_url": url} for url in urls]}
    monkeypatch.setattr(upgrade, "urlopen", lambda url, timeout: BytesIO(json.dumps(data).encode()))


@pytest.fixture
def tool(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    env = isolated / "tools/orch"
    env.mkdir(parents=True)
    (env / "uv-receipt.toml").touch()
    monkeypatch.setattr(sys, "prefix", str(env))
    uv = isolated / "bin/uv.exe"
    monkeypatch.setattr(programs, "resolve", lambda name: uv if name == "uv" else None)

    def fake_uv(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv[:3] == [str(uv), "tool", "dir"]
        output = str(uv.parent if "--bin" in argv else env.parent)
        return subprocess.CompletedProcess(argv, 0, output + "\n", "")

    monkeypatch.setattr(subprocess, "run", fake_uv)
    monkeypatch.setattr(upgrade, "check_idle", Mock())
    monkeypatch.setattr(upgrade, "urlopen", Mock(side_effect=AssertionError("unexpected network")))
    return env


def test_process_paths_and_parents(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = isolated / "tools/orch"
    launcher = isolated / "bin/orch.exe"
    python = env / "Scripts/python.exe"
    other = isolated / "tools/orch-demo/Scripts/python.exe"
    processes = [
        (1, 0, launcher, "upgrade"), (2, 1, python, "upgrade"),
        (3, 0, launcher, "tui"), (4, 3, other, "tui-child"),
        (5, 0, python, "server run"), (6, 0, python, "_drive"),
        (7, 0, other, "other"), (8, 7, other, "other-child"),
        (9, 0, python, "wait"), (10, 0, python, "autopilot"),
    ]
    monkeypatch.setattr(psutil, "Process", lambda: SimpleNamespace(pid=2, parents=lambda: [SimpleNamespace(pid=1)]))
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: [
        SimpleNamespace(info=dict(pid=pid, ppid=ppid, exe=str(exe), cmdline=[str(exe), cmd]))
        for pid, ppid, exe, cmd in processes])
    with pytest.raises(upgrade.UpgradeError) as exc:
        upgrade.check_idle(env, launcher)
    for name in ("tui", "tui-child", "server run", "_drive", "wait", "autopilot"):
        assert name in str(exc.value)
    assert "other" not in str(exc.value) and "PID 1 " not in str(exc.value) and "PID 2 " not in str(exc.value)


def test_clone(isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sys, "prefix", str(isolated))
    assert cli.main(["upgrade"]) == 2
    assert "git pull and uv sync" in capsys.readouterr().err


def test_busy_before_lookup(tool: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upgrade, "check_idle", Mock(side_effect=upgrade.UpgradeError("busy")))
    with pytest.raises(upgrade.UpgradeError, match="busy"):
        upgrade.upgrade(None)


def test_no_release(tool: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_release(monkeypatch, "https://example.invalid/source.zip")
    with pytest.raises(upgrade.UpgradeError, match="No wheel"):
        upgrade.upgrade(None)


def test_up_to_date(tool: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake_release(monkeypatch, WHEEL)
    monkeypatch.setattr(orch, "__version__", "1.0.0")
    monkeypatch.setattr(upgrade, "detach", Mock(side_effect=AssertionError))
    assert cli.main(["upgrade"]) == 0
    assert "up to date" in capsys.readouterr().out


def test_older_source(tool: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(orch, "__version__", "1.1.0")
    monkeypatch.setattr(upgrade, "detach", Mock(side_effect=AssertionError))
    monkeypatch.setattr(upgrade, "install", Mock(side_effect=AssertionError))
    assert cli.main(["upgrade", "--source", WHEEL]) == 0
    message = capsys.readouterr().out
    assert "1.0.0 is older than installed orch 1.1.0" in message
    assert "up to date" not in message


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("retry", [False, True])
def test_windows_launch(tool: Path, isolated: Path, monkeypatch: pytest.MonkeyPatch,
                        local: bool, retry: bool) -> None:
    monkeypatch.setattr(orch, "__version__", "0.2.0")
    if sys.platform != "win32":
        monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
        monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
        monkeypatch.setattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000, raising=False)
        monkeypatch.setattr(subprocess, "DETACHED_PROCESS", 8, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "_base_executable", str(isolated / "base/python.exe"), raising=False)
    monkeypatch.setattr(psutil, "Process", lambda: SimpleNamespace(
        pid=11, parents=lambda: [SimpleNamespace(pid=12, exe=lambda: str(tool / "Scripts/orch.exe"))]))
    launch = Mock()
    if retry:
        denied = PermissionError("access denied")
        denied.winerror = 5
        launch.side_effect = [denied, Mock()]
    monkeypatch.setattr(subprocess, "Popen", launch)
    if local:
        path = isolated / "demo files/orch-1.0.0-py3-none-any.whl"
        path.parent.mkdir()
        path.touch()
        wheel = path.as_uri()
        upgrade.upgrade(str(path.relative_to(isolated)))
    else:
        fake_release(monkeypatch, "https://example.invalid/source.zip", WHEEL)
        wheel = WHEEL
        upgrade.upgrade(None)
    args = launch.call_args.args[0]
    assert args[0] == sys._base_executable
    assert "11,12" in args
    assert launch.call_count == (2 if retry else 1)
    for index, call in enumerate(launch.call_args_list):
        flags = call.kwargs["creationflags"]
        assert flags & subprocess.CREATE_NO_WINDOW
        assert not flags & subprocess.DETACHED_PROCESS
        assert bool(flags & subprocess.CREATE_BREAKAWAY_FROM_JOB) == (index == 0)
        assert Path(call.kwargs["stdout"].name) == isolated / "home/upgrade.log"
        assert call.kwargs["stderr"] == subprocess.STDOUT
    assert args[-6:] == ["install", "--force", "--managed-python", "--python", "3.14", f"orch[tui,app] @ {wheel}"]
    assert "orch" not in args
    assert wheel in (isolated / "home/upgrade.log").read_text(encoding="utf-8")


def test_supervisor_rechecks_before_install(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock(return_value=SimpleNamespace(returncode=2))
    monkeypatch.setattr(subprocess, "run", run)
    assert upgrade._supervise("python", "11,12", "orch.exe", "uv") == 1
    run.assert_called_once_with(["python", "-I", "-m", "orch.upgrade", "--check", "11,12", "orch.exe"])


def test_wait_before_recheck(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events = []
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(wait=lambda timeout: events.append(pid)))
    monkeypatch.setattr(upgrade, "check_idle", lambda env, launcher: events.append("check"))
    upgrade._wait_and_check([11, 12], isolated / "orch.exe")
    assert events == [11, 12, "check"]


@pytest.mark.parametrize("permanent", [False, True])
def test_retry_and_verify(isolated: Path, monkeypatch: pytest.MonkeyPatch, permanent: bool) -> None:
    launcher = isolated / "orch.exe"
    command = ["uv", *upgrade.INSTALL, f"orch[tui,app] @ {WHEEL}"]
    calls = []

    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1 if permanent or len(calls) == 1 else 0)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(upgrade.time, "sleep", lambda seconds: None)
    if permanent:
        with pytest.raises(upgrade.UpgradeError, match="--version failed") as exc:
            upgrade.install(command, launcher)
        assert upgrade._repair(command) in str(exc.value)
    else:
        upgrade.install(command, launcher)
    assert calls[:-1] == [command] * (5 if permanent else 2)
    assert calls[-1] == [str(launcher), "--version"]
