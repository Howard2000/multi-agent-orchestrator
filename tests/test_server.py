"""Per-directory server discovery, lifecycle, and CLI integration."""

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict, replace
import http.client
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, TypeVar
from unittest.mock import patch

import psutil
import pytest

from orch import autopilot, cli, doctor, integration, tray
from orch.config import Config, Project, load_config
from orch.locks import FileLock
from orch.server_state import ServerState, read_state, write_state
from orch.states import State
from orch.store import TaskRecord, TaskStore
from orch.taskspec import TaskSpec
from orch.web import server
from test_autopilot import Scenario, change_restart_config, dead_run, scenario
from test_pipeline import pipeline_env


@pytest.fixture
def config(tmp_path: Path) -> Config:
    path = tmp_path / "config with spaces.yaml"
    path.write_text("version: 1\nserver: {data_dir: data}\n"
                    "workers: {fake: {type: claude-code, executable: fake}}\n"
                    "profiles: {default: {worker: fake, model: fake, effort: low}}\n",
                    encoding="utf-8")
    return load_config(path)


T = TypeVar("T")


def wait_for(check: Callable[[], T | None]) -> T:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = check()
        if result is not None:
            return result
        time.sleep(0.02)
    pytest.fail("timed out waiting for server")


def get(state: ServerState, path: str) -> Any:
    connection = http.client.HTTPConnection(state.host, state.port, timeout=3)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        assert response.status == 200
        return json.load(response)
    finally:
        connection.close()


def state_for(pid: int) -> ServerState:
    return ServerState(pid, psutil.Process(pid).create_time(), "localhost", 1234,
                       "http://localhost:1234/", "test", "2026-01-01T00:00:00+00:00",
                       "0.1.0", "config.yaml", 0)


def test_state_identity_and_atomic_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = state_for(os.getpid())
    write_state(tmp_path, state)
    assert read_state(tmp_path) == state
    with monkeypatch.context() as patch:
        def fail_replace(*args: Any) -> None:
            raise PermissionError("cannot replace")

        patch.setattr(os, "replace", fail_replace)
        with pytest.raises(PermissionError):
            write_state(tmp_path, replace(state, port=999))
    assert read_state(tmp_path) == state
    for stale in (replace(state, pid_created=state.pid_created - 2), replace(state, pid=-1)):
        write_state(tmp_path, stale)
        assert read_state(tmp_path) is None
        assert list(tmp_path.iterdir()) == [tmp_path / "server.json"]


def test_state_reader_during_unlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def pending_delete(path: Path, **kwargs: Any) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError(path)
        raise FileNotFoundError(path)

    monkeypatch.setattr(Path, "read_text", pending_delete)
    assert read_state(tmp_path) is None
    assert attempts == 2


def test_run_single_instance_and_ticks(config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    config.projects["demo"] = Project("demo", tmp_path / "repo", "main", tmp_path / "wt")
    data_dir = config.server.data_dir
    task = TaskStore(data_dir).create(TaskSpec("T-001", "demo", "Task", [], None, [], [], "", None), "default")
    task.transition(State.QUEUED)
    calls: list[str] = []

    def launch(record: TaskRecord) -> int:
        calls.append(record.id)
        record.update(pid=os.getpid(), pid_created=psutil.Process().create_time())
        return os.getpid()

    thread = threading.Thread(target=server.run_server, args=(config,),
                              kwargs=dict(host="127.0.0.1", port=0, schedule_interval=0.05, launch=launch))
    thread.start()
    try:
        state = wait_for(lambda: read_state(data_dir))
        assert state.port and state.url == f"http://127.0.0.1:{state.port}/"
        assert (data_dir / "server.lock").is_file()
        assert get(state, "/api/v1/tasks")[0]["id"] == task.id
        assert server.run_server(config, host="invalid", port=state.port) == 0
        assert f"orch server already running: {state.url} (pid {state.pid})" in capsys.readouterr().out

        def launched_status() -> dict[str, Any] | None:
            status = get(state, "/api/v1/server")
            return status if status["launched_total"] else None

        status = wait_for(launched_status)
        assert calls == [task.id]
        assert status == {"pid": state.pid, "version": state.version, "started": state.started,
                          "uptime_s": status["uptime_s"], "url": state.url, "schedule_interval": 0.05,
                          "last_tick": status["last_tick"], "last_tick_duration_s": status["last_tick_duration_s"],
                          "last_tick_error": None, "tick_count": status["tick_count"], "launched_total": 1, "quota": []}
        assert status["last_tick"] and status["last_tick_duration_s"] >= 0 and status["uptime_s"] >= 0
        assert status["tick_count"] >= 1

        def fail(*args: Any, **kwargs: Any) -> list[str]:
            raise RuntimeError("tick failure")

        monkeypatch.setattr(server.scheduler, "schedule", fail)
        def failed_status() -> dict[str, Any] | None:
            info = get(state, "/api/v1/server")
            return info if info["last_tick_error"] else None

        failed = wait_for(failed_status)
        assert failed["last_tick_error"] == "tick failure" and failed["tick_count"] > status["tick_count"]
        assert get(state, "/api/tasks")[0]["id"] == task.id
    finally:
        (data_dir / "server.stop").touch()
        thread.join(5)
    assert not thread.is_alive()
    for name in ("server.json", "server.stop", "server.lock"):
        assert not (data_dir / name).exists()


@pytest.mark.parametrize("waiting_for", ["branch", "registry", "state", "probe"])
def test_close_interrupts_restart(scenario: Scenario, waiting_for: str) -> None:
    config = scenario.env.config
    original = dead_run(scenario)
    started = threading.Event()
    if waiting_for == "registry":
        path = integration._registry_path(config, config.project("demo")).with_suffix(".lock")
    elif waiting_for == "state":
        path = scenario.directory / "state.lock"
    else:
        path = autopilot._start_lock(config, "demo", "M1").path
    held = FileLock(path, timeout=1)
    remove_stale = FileLock._remove_stale

    def contended(lock: FileLock) -> None:
        if lock.path == held.path:
            started.set()
        remove_stale(lock)

    def probe(worker: Any, settings: Any, project: Any, data_dir: Path, abort: threading.Event) -> tuple[str, str]:
        if waiting_for != "probe":
            return "ok", "passed"
        started.set()
        abort.wait(8)
        return "fail", "aborted"

    with patch.object(autopilot, "subprocess") as processes:
        with (nullcontext() if waiting_for == "probe" else held,
              patch.object(FileLock, "_remove_stale", contended),
              patch.object(doctor, "probe_sandbox", probe)):
            instance = server.make_server(config, host="127.0.0.1", port=0, schedule_interval=60)
            try:
                instance.restart_scan.set()
                assert started.wait(5)
            finally:
                before = time.monotonic()
                instance.server_close()
            assert time.monotonic() - before < 3
            assert instance.restarter and not instance.restarter.is_alive()
        processes.Popen.assert_not_called()
        assert autopilot._read(scenario.directory / "state.json") == asdict(original)
        assert not scenario.events.read()

        processes.Popen.return_value.pid = os.getpid()
        autopilot.restart_dead_runs(config)
        processes.Popen.assert_called_once()
        assert autopilot.list_runs(config)[0]["restarts"] == 1


def test_detached_cli(config: Config) -> None:
    def command(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "orch.cli", "--config", str(config.path),
                               "server", *args], capture_output=True, encoding="utf-8", timeout=25)

    assert command("status").returncode == 3
    try:
        start = command("start", "--headless", "--port", "0", "--schedule-interval", "0.1")
        assert start.returncode == 0, start.stderr
        state = read_state(config.server.data_dir)
        assert state and f"orch server started: {state.url} (pid {state.pid})" in start.stdout
        assert state.url in (config.server.data_dir / "logs" / "server.log").read_text(encoding="utf-8")
        assert "already running" in command("start").stdout
        status = command("status", "--json")
        assert status.returncode == 0, status.stderr
        info = json.loads(status.stdout)
        assert info["pid"] == state.pid and info["config"] == str(config.path.resolve())
        assert info["url"] == state.url and "last_tick_error" in info
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as driver:
            restart = command("restart")
            assert restart.returncode == 0, restart.stderr
            replacement = read_state(config.server.data_dir)
            assert replacement and replacement.pid != state.pid
            assert f"{replacement.url} (pid {replacement.pid})" in restart.stdout
            assert replacement.host == state.host and replacement.port == state.port
            assert replacement.schedule_interval == 0.1 and replacement.headless is True
            assert driver.poll() is None
    finally:
        stop = command("stop", "--timeout", "5")
    assert stop.returncode == 0 and "stopped" in stop.stdout, stop.stderr
    assert command("status").returncode == 3
    stop = command("stop")
    assert stop.returncode == 0 and "orch server is not running" in stop.stdout


def test_restart_scans_use_current_config(scenario: Scenario, capsys: pytest.CaptureFixture[str]) -> None:
    config = scenario.env.config
    dead_run(scenario)
    original = config.path.read_text(encoding="utf-8")
    change_restart_config(config, 0)
    instance = server.make_server(load_config(config.path), host="127.0.0.1", port=0, schedule_interval=60)

    def scan() -> None:
        instance.restart_scan.set()
        wait_for(lambda: None if instance.restart_scan.is_set() else True)

    try:
        with (patch.object(autopilot, "launch_background") as launch,
              patch.object(autopilot, "parse_config", wraps=autopilot.parse_config) as parse):
            scan()
            scan()
            parse.assert_called_once()
            launch.assert_not_called()
            change_restart_config(config, 1)
            scan()
            launch.assert_called_once()
            assert launch.call_args.args[0].autopilot.auto_restart == 1
            change_restart_config(config, 0)
            scan()
            launch.assert_called_once()
            for reason in ("data_dir_changed", "invalid_config"):
                change_restart_config(config, reason)
                run, = autopilot.list_runs(config, explain_stops=True)
                assert run["restart_status"] == reason and "cannot restart" in run["explanation"]["summary"]
                scan()
                scan()
                assert capsys.readouterr().err.count(reason) == 1
                launch.assert_called_once()
            config.path.write_text(original, encoding="utf-8")
            scan()
            assert launch.call_count == 2
    finally:
        instance.server_close()


def test_restart_when_stopped(config: Config) -> None:
    with patch.object(cli, "_start_server", return_value=0) as start:
        assert cli.main(["server", "restart", "--config", str(config.path), "--port", "0", "--headless"]) == 0
        start.assert_called_once_with(config, config.server.host, 0, 5.0, headless=True)


@pytest.mark.parametrize("legacy", [True, False])
def test_restart_settings(config: Config, legacy: bool) -> None:
    data_dir = config.server.data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    state = state_for(os.getpid())
    contents = asdict(state)
    if legacy:
        for key in ("host", "port", "schedule_interval", "headless"):
            del contents[key]
    (data_dir / "server.json").write_text(json.dumps(contents), encoding="utf-8")
    current = read_state(data_dir)
    assert current and current.host == state.host and current.port == state.port
    options = [] if legacy else ["--host", "127.0.0.1", "--port", "0", "--schedule-interval", "1.5", "--headless"]
    with patch.object(cli, "_spawn_server") as spawn:
        spawn.return_value.wait.return_value = 0
        assert cli.main(["--config", str(config.path), "server", "restart", *options]) == 0
        spawn.return_value.wait.assert_called_once()
        assert (data_dir / "server.stop").exists()
        expected = (["--host", config.server.host, "--port", str(config.server.port), "--schedule-interval", "5.0"]
                    if legacy else options)
        assert spawn.call_args.args[0] == [
            cli.console_python(), "-m", "orch.cli", "--config", str(config.path.resolve()),
            "server", "_restart", str(state.pid), str(state.pid_created), *expected,
        ]


def test_restart_spawn_failure_leaves_server_running(config: Config, capsys: pytest.CaptureFixture[str]) -> None:
    data_dir = config.server.data_dir
    state = state_for(os.getpid())
    write_state(data_dir, state)
    with patch.object(cli, "_spawn_server", side_effect=OSError("helper unavailable")):
        assert cli.main(["--config", str(config.path), "server", "restart"]) == 2
    assert not (data_dir / "server.stop").exists() and read_state(data_dir) == state
    assert "helper unavailable" in capsys.readouterr().err


@pytest.mark.parametrize("timeout", [True, False])
def test_restart_helper_failure(config: Config, monkeypatch: pytest.MonkeyPatch, timeout: bool) -> None:
    state = state_for(os.getpid())
    monkeypatch.setattr(cli, "_RESTART_TIMEOUT", 0)
    created = state.pid_created if timeout else state.pid_created - 10
    args = ["--config", str(config.path), "server", "_restart", str(state.pid), str(created)]
    with (patch.object(cli.winfocus, "show_restart_error") as message,
          patch.object(cli, "_start_server", return_value=2) as start):
        assert cli.main(args) == 2
        assert start.call_count == (0 if timeout else 1)
        log = config.server.data_dir / "logs" / "server.log"
        reason = log.read_text(encoding="utf-8").strip()
        assert ("timed out" if timeout else "failed to start") in reason
        message.assert_called_once_with(reason, log)


def test_foreground_http_shutdown(config: Config, monkeypatch: pytest.MonkeyPatch,
                                  capsys: pytest.CaptureFixture[str]) -> None:
    factory = server.make_server
    bound: list[ThreadingHTTPServer] = []

    def capture(*args: Any, **kwargs: Any) -> ThreadingHTTPServer:
        httpd = factory(*args, **kwargs)
        bound.append(httpd)
        return httpd

    monkeypatch.setattr(server, "make_server", capture)
    monkeypatch.setitem(sys.modules, "pystray", None)
    thread = threading.Thread(target=cli.main, args=(["server", "run", "--config", str(config.path),
                                                       "--port", "0", "--schedule-interval", "0"],))
    thread.start()
    try:
        wait_for(lambda: read_state(config.server.data_dir))
        bound[0].shutdown()
    finally:
        thread.join(5)
    assert not thread.is_alive() and read_state(config.server.data_dir) is None
    assert capsys.readouterr().err.strip() == (
        'orch server: tray needs the optional dependency: pip install "orch[app]"; running headless')


def test_foreground_tray_can_request_server_shutdown(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def fake_tray(active_config: Config, *, stop: threading.Event, url: str,
                  request_stop: Callable[[], None]) -> None:
        state = read_state(config.server.data_dir)
        calls.append((active_config.path, state.url if state else None, url))
        request_stop()
        calls.append((stop.wait(3), read_state(config.server.data_dir) is not None))

    monkeypatch.setattr(tray, "check_dependencies", lambda: None)
    monkeypatch.setattr(server, "run_tray", fake_tray)
    args = ["--config", str(config.path), "server", "run", "--port", "0", "--schedule-interval", "0"]
    thread = threading.Thread(target=cli.main, args=(args,), daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive()
    assert len(calls) == 2
    assert calls[0][0] == config.path and calls[0][1] == calls[0][2]
    assert calls[1] == (True, True)
    assert read_state(config.server.data_dir) is None
    assert not (config.server.data_dir / "server.stop").exists()


@pytest.mark.parametrize(("command", "flag", "configured"), [
    (["server", "run"], ["--headless"], True),
    (["server", "run"], [], False),
    (["serve"], [], True),
])
def test_headless_does_not_probe_tray(config: Config, monkeypatch: pytest.MonkeyPatch, command: list[str],
                                     flag: list[str], configured: bool) -> None:
    config.server.tray = configured
    monkeypatch.setattr(cli, "load_config", lambda _: config)

    def unexpected_probe() -> None:
        pytest.fail("headless commands should not check for tray dependencies")

    def run(config: Config, *, tray: bool = False, **kwargs: Any) -> int:
        assert tray is False
        return 0

    monkeypatch.setattr(tray, "check_dependencies", unexpected_probe)
    monkeypatch.setattr(server, "run_server", run)
    assert cli.main(["--config", str(config.path), *command, *flag]) == 0


@pytest.mark.parametrize("headless", [False, True])
def test_start_passes_headless_only_when_requested(config: Config, monkeypatch: pytest.MonkeyPatch,
                                                   headless: bool) -> None:
    commands = []

    def spawn(command: list[str], log: Any) -> Any:
        commands.append(command)
        write_state(config.server.data_dir, state_for(os.getpid()))
        return psutil.Process(os.getpid())

    monkeypatch.setattr(cli, "_spawn_server", spawn)
    args = ["--config", str(config.path), "server", "start", "--port", "0"]
    if headless:
        args.append("--headless")
    assert cli.main(args) == 0
    assert len(commands) == 1 and ("--headless" in commands[0]) is headless


def test_start_failure_log_tail(config: Config, capsys: pytest.CaptureFixture[str]) -> None:
    log = config.server.data_dir / "logs" / "server.log"
    log.parent.mkdir(parents=True)
    log.write_text("".join(f"previous line {n}\n" for n in range(30)), encoding="utf-8")
    assert cli.main(["server", "start", "--headless", "--config", str(config.path),
                     "--host", "invalid", "--port", "0"]) == 2
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 21 and lines[1] == "previous line 11"
    assert "server.host" in lines[-1]
    assert log.read_text(encoding="utf-8").startswith("previous line 0\n")
    assert read_state(config.server.data_dir) is None


def test_windows_breakaway_retry(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    attempted: list[int] = []
    normal, breakaway = 0x8000200, 0x1000000
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", breakaway, raising=False)
    monkeypatch.setattr(cli, "background_options", lambda: {"creationflags": normal})

    def spawn(command: list[str], **options: Any) -> Any:
        attempted.append(options["creationflags"])
        if len(attempted) == 1:
            error = PermissionError("access denied")
            error.winerror = 5
            raise error
        state = state_for(os.getpid())
        write_state(config.server.data_dir, state)
        return psutil.Process(state.pid)

    monkeypatch.setattr(subprocess, "Popen", spawn)
    assert cli.main(["--config", str(config.path), "server", "start", "--port", "0"]) == 0
    assert attempted == [normal | breakaway, normal]


def test_stop_escalates_only_server_pid(config: Config, tmp_path: Path) -> None:
    # Record the interpreter's actual PID on Windows, where Popen can be a venv shim.
    pids = tmp_path / "pids"
    script = ("import os, subprocess, sys, time\n"
              "from pathlib import Path\n"
              "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
              "Path(sys.argv[1]).write_text(f'{os.getpid()} {child.pid}', encoding='utf-8')\n"
              "time.sleep(30)\n")
    process = subprocess.Popen([sys.executable, "-c", script, str(pids)])
    child = None
    try:
        def read_pids() -> str | None:
            if pids.exists():
                return pids.read_text(encoding="utf-8") or None
            return None

        contents = wait_for(read_pids)
        pid, child_pid = map(int, contents.split())
        child = psutil.Process(child_pid)
        write_state(config.server.data_dir, state_for(pid))
        assert cli.main(["--config", str(config.path), "server", "stop", "--timeout", "0.05"]) == 0
        process.wait(timeout=5)
        assert child.is_running() and child.status() != psutil.STATUS_ZOMBIE
        assert read_state(config.server.data_dir) is None
        assert not (config.server.data_dir / "server.stop").exists()
    finally:
        if child and child.is_running():
            for descendant in child.children(recursive=True):
                descendant.kill()
            child.kill()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def test_autostart(config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                   capsys: pytest.CaptureFixture[str]) -> None:
    args = ["--config", str(config.path), "server", "autostart"]
    monkeypatch.setattr(sys, "platform", "linux")
    assert cli.main([*args, "status"]) == 2
    assert "autostart is only supported on Windows" in capsys.readouterr().err
    monkeypatch.setattr(sys, "platform", "win32")
    scheduler = tmp_path / ("schtasks.exe" if os.name == "nt" else "schtasks")
    scheduler.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("PATHEXT", ".EXE")
    executable = tmp_path / "with spaces" / "python.exe"
    executable.parent.mkdir()
    monkeypatch.setattr(sys, "executable", str(executable))
    commands: list[list[str]] = []
    returncode = 0

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout="task scheduler output")

    monkeypatch.setattr(subprocess, "run", run)
    for python in (executable, executable.with_name("pythonw.exe")):
        python.touch()
        assert cli.main([*args, "enable"]) == 0
        assert commands.pop() == [str(scheduler), "/Create", "/SC", "ONLOGON", "/RL", "LIMITED", "/F",
                                  "/TN", "orch-server", "/TR",
                                  f'"{python}" -m orch.cli --config "{config.path}" server start']
    assert cli.main([*args, "disable"]) == 0
    assert commands.pop() == [str(scheduler), "/Delete", "/F", "/TN", "orch-server"]
    returncode = 1
    assert cli.main([*args, "status"]) == 2
    assert commands.pop() == [str(scheduler), "/Query", "/TN", "orch-server"]
    assert "task scheduler output" in capsys.readouterr().err


@pytest.mark.parametrize("sibling", [True, False])
def test_background_children_use_console_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                sibling: bool) -> None:
    # Autostart runs under pythonw; a GUI-subsystem driver would give every console
    # child (codex, git, MSBuild) its own visible window.
    pythonw = tmp_path / "pythonw.exe"
    pythonw.touch()
    if sibling:
        (tmp_path / "python.exe").touch()
    monkeypatch.setattr(sys, "executable", str(pythonw))
    assert cli.console_python() == str(tmp_path / ("python.exe" if sibling else "pythonw.exe"))


def test_console_python_keeps_console_interpreter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "executable", r"C:\venv\Scripts\python.exe")
    assert cli.console_python() == r"C:\venv\Scripts\python.exe"
