import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock, patch

import psutil
import pytest

from orch import proc


@pytest.mark.skipif(os.name != "nt", reason="Windows command scripts")
@pytest.mark.parametrize("cwd_on_path", [False, True])
def test_streaming_cmd_from_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cwd_on_path: bool) -> None:
    folder = tmp_path / "demo tools"
    folder.mkdir()
    (folder / "demo.cmd").write_text("@echo selected %1\n", encoding="utf-8")
    cwd = folder if cwd_on_path else tmp_path
    monkeypatch.chdir(cwd)
    if not cwd_on_path:
        (cwd / "demo.cmd").write_text("@echo wrong\n", encoding="utf-8")
    env = {**os.environ, "PATH": str(folder), "PATHEXT": ".CMD"}
    args = ["demo", "test"]
    lines: list[str] = []
    result = proc.run_streaming(args, cwd=cwd, env=env, stdin_text=None, timeout_s=10,
                                on_stdout_line=lines.append)
    assert result.exit_code == 0 and "".join(lines).strip() == "selected test"
    assert args == ["demo", "test"]


def test_streaming_missing_program(tmp_path: Path) -> None:
    env = {"PATH": str(tmp_path / "empty")}
    with pytest.raises(proc.ProcError, match="missing-demo not found on PATH"):
        proc.run_streaming(["missing-demo"], cwd=tmp_path, env=env, stdin_text=None, timeout_s=10)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert 0 < seconds <= 0.2
        self.now += seconds


@pytest.mark.parametrize("stage", ["first", "second", "children", "kill", "wait", "wait_error"])
def test_stop_tree_already_gone(stage: str) -> None:
    process = Mock(pid=123)
    process.create_time.return_value = 42
    process.children.return_value = []
    gone = psutil.NoSuchProcess(process.pid)
    with patch.object(psutil, "Process") as lookup, patch.object(
            psutil, "wait_procs", return_value=([process], [])) as wait:
        lookup.side_effect = [gone if stage == "first" else process, gone if stage == "second" else process]
        if stage == "children":
            process.children.side_effect = gone
        if stage == "kill":
            process.kill.side_effect = gone
        if stage == "wait_error":
            wait.side_effect = gone
        proc.stop_tree(process.pid, created=42)
        if stage in {"kill", "wait", "wait_error"}:
            process.kill.assert_called_once_with()
            wait.assert_called_once_with([process], timeout=5)
        else:
            process.kill.assert_not_called()
            wait.assert_not_called()


@pytest.mark.parametrize("survives", [False, True])
def test_stop_tree_access_denied(survives: bool) -> None:
    process = Mock(pid=123)
    process.create_time.return_value = 42
    process.children.return_value = []
    process.kill.side_effect = psutil.AccessDenied(process.pid)
    process.is_running.return_value = survives
    with patch.object(psutil, "Process", return_value=process), patch.object(
            psutil, "wait_procs", return_value=([], [process]) if survives else ([process], [])) as wait:
        if survives:
            with pytest.raises(proc.ProcError, match="123"):
                proc.stop_tree(process.pid, created=42)
        else:
            proc.stop_tree(process.pid, created=42)
        process.kill.assert_called_once_with()
        wait.assert_called_once_with([process], timeout=5)


@pytest.mark.parametrize("survives", [False, True])
def test_stop_tree_kill_and_wait_denied(survives: bool) -> None:
    clock = FakeClock()
    process = Mock(pid=123)
    process.create_time.return_value = 42
    process.children.return_value = []
    process.kill.side_effect = psutil.AccessDenied(process.pid)
    process.wait.side_effect = psutil.AccessDenied(process.pid)
    process.is_running.side_effect = lambda: survives or clock.now < 0.2
    with (patch.object(proc, "time", clock), patch.object(psutil, "Process", return_value=process),
          patch.object(psutil, "wait_procs", side_effect=psutil.AccessDenied(process.pid))):
        if survives:
            with pytest.raises(proc.ProcError, match="123"):
                proc.stop_tree(process.pid, created=42)
            assert clock.now == pytest.approx(5)
        else:
            proc.stop_tree(process.pid, created=42)
            assert 0.2 <= clock.now < 5
    process.kill.assert_called_once_with()


@pytest.mark.parametrize("error", [psutil.AccessDenied(456), psutil.NoSuchProcess(456), OSError("wait failed")])
@pytest.mark.parametrize("survives", [False, True])
def test_stop_tree_wait_error_preserves_sibling_deadline(error: Exception, survives: bool) -> None:
    clock = FakeClock()
    parent, child, sibling = Mock(pid=123), Mock(pid=456), Mock(pid=789)
    parent.create_time.return_value = 42
    parent.children.return_value = [child, sibling]
    parent.is_running.return_value = False
    child.wait.side_effect = error
    child.is_running.return_value = False
    sibling.wait.side_effect = psutil.TimeoutExpired(0)
    sibling.is_running.side_effect = lambda: survives or clock.now < 1.5

    def interrupted_wait(tree: list[psutil.Process], timeout: float) -> None:
        assert tree == [child, sibling, parent] and timeout == 5
        clock.now += 1.23
        raise error

    with (patch.object(proc, "time", clock), patch.object(psutil, "Process", return_value=parent),
          patch.object(psutil, "wait_procs", side_effect=interrupted_wait)):
        if survives:
            with pytest.raises(proc.ProcError, match="789") as failure:
                proc.stop_tree(parent.pid, created=42)
            assert "123" not in str(failure.value) and "456" not in str(failure.value)
            assert clock.now == pytest.approx(5)
        else:
            proc.stop_tree(parent.pid, created=42)
            assert 1.5 <= clock.now < 5
    parent.wait.assert_called_once_with(timeout=0)


def test_stop_tree_pid_reused_between_lookups() -> None:
    original, replacement = Mock(pid=123), Mock(pid=123)
    original.create_time.return_value = 42
    replacement.create_time.return_value = 42.5
    with patch.object(psutil, "Process", side_effect=[original, replacement]):
        proc.stop_tree(original.pid, created=42)
    replacement.children.assert_not_called()
    replacement.kill.assert_not_called()


def test_stop_tree_checks_each_survivor() -> None:
    parent = Mock(pid=123)
    parent.create_time.return_value = 42
    child, other = Mock(pid=456), Mock(pid=789)
    parent.children.return_value = [child, other]
    other.kill.side_effect = PermissionError()
    tree = [child, other, parent]
    # The parent exits just after the wait, while both descendants survive.
    parent.is_running.return_value = False
    child.is_running.return_value = other.is_running.return_value = True
    with patch.object(psutil, "Process", return_value=parent), patch.object(
            psutil, "wait_procs", return_value=([], tree)) as wait:
        with pytest.raises(proc.ProcError, match="456, 789") as error:
            proc.stop_tree(parent.pid, created=42)
        assert "123" not in str(error.value)
        wait.assert_called_once_with(tree, timeout=5)
    for target in tree:
        target.kill.assert_called_once_with()


def test_stop_tree_unknown_identity() -> None:
    process = Mock(pid=123)
    process.is_running.side_effect = [True, False]
    with patch.object(psutil, "Process", return_value=process):
        with pytest.raises(proc.ProcError, match="identify.*123"):
            proc.stop_tree(process.pid, created=None)
        proc.stop_tree(process.pid, created=None)
    process.kill.assert_not_called()


def test_stop_tree_real_child() -> None:
    script = """
import signal, subprocess, sys, time
if hasattr(signal, "SIGCHLD"):
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
subprocess.Popen([sys.executable, "-c", "import os, time; print(os.getpid(), flush=True); time.sleep(60)"])
time.sleep(60)
"""
    with subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE) as parent:
        child = None
        try:
            assert parent.stdout is not None
            child = psutil.Process(int(parent.stdout.readline()))
            root = psutil.Process(parent.pid)
            assert root.is_running() and child.is_running()
            proc.stop_tree(parent.pid, created=root.create_time())
            assert not root.is_running() and not child.is_running()
        finally:
            if child is not None and child.is_running():
                proc.kill_tree(child.pid, created=child.create_time())
            if parent.poll() is None:
                proc.kill_tree(parent.pid)
