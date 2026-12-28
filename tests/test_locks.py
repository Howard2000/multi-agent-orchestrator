import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from orch import locks
from orch.locks import FileLock


def test_acquire_release(tmp_path: Path) -> None:
    path = tmp_path / "locks" / "project.tests.lock"
    with FileLock(path, timeout=None) as first:
        assert first.acquired
        assert path.read_text(encoding="utf-8") == str(os.getpid())
        with FileLock(path, timeout=0.01) as second:
            assert not second.acquired
    assert not path.exists() and not first.acquired


def test_stale_takeover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "lock"
    path.write_text("987654321", encoding="utf-8")
    monkeypatch.setattr(locks.psutil, "pid_exists", lambda pid: False)
    with FileLock(path, timeout=0.1) as lock:
        assert lock.acquired
    assert not path.exists()


@pytest.mark.parametrize("already_set", [False, True])
def test_wait_with_abort(tmp_path: Path, already_set: bool) -> None:
    path = tmp_path / "lock"
    abort = threading.Event()
    if already_set:
        abort.set()
    timer = threading.Timer(0.1, abort.set)
    with FileLock(path, timeout=1) as owner:
        timer.start()
        try:
            started = time.monotonic()
            with FileLock(path, timeout=None, abort=abort) as contender:
                assert not contender.acquired
            assert time.monotonic() - started < 1
            assert owner.acquired and path.exists()
        finally:
            timer.cancel()
            timer.join()


def test_wait_until_release(tmp_path: Path) -> None:
    path = tmp_path / "lock"
    with FileLock(path, timeout=1) as owner:
        timer = threading.Timer(0.1, lambda: owner.__exit__(None, None, None))
        timer.start()
        try:
            with FileLock(path, timeout=None) as contender:
                assert contender.acquired
        finally:
            timer.join()


@pytest.mark.parametrize("cancel", [False, True])
def test_doctor_test_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool) -> None:
    from orch import doctor
    from orch.config import BuildSpec, Config, Limits, Profile, Project, Routing, ServerConfig, TestSpec
    from orch.proc import ProcResult

    tools = tmp_path / "tools"
    tools.mkdir()
    suffix = ".cmd" if os.name == "nt" else ""
    build = tools / f"fake-build{suffix}"
    smoke = tools / f"fake-test{suffix}"
    for program in (build, smoke):
        program.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setenv("PATHEXT", ".CMD")

    project = Project("demo", tmp_path, "main", tmp_path, exclusive_tests=True,
                      build=BuildSpec("fake-build", error_parser="none"),
                      tests=[TestSpec("smoke", "fake-test", timeout_sec=1)])
    config = Config(tmp_path / "orch.yaml", ServerConfig(data_dir=tmp_path / "data"), {},
                    {"default": Profile("default", "fake", "low")}, [], Routing([], "default"),
                    Limits(), {"demo": project})
    path = locks.test_lock_path(config.server.data_dir, project.name)
    built = threading.Event()
    abort = threading.Event()
    calls: list[Path] = []
    owner = FileLock(path, timeout=1)

    def sandbox_exec(args: list[str], **kwargs: Any) -> ProcResult:
        program = Path(args[0])
        calls.append(program)
        if program == build:
            assert owner.acquired
            built.set()
        else:
            assert not owner.acquired and path.exists()
            assert kwargs["timeout_s"] == 1
        log = kwargs["log_path"]
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("ok", encoding="utf-8")
        return ProcResult(0, False, False, 0.01)

    worker = SimpleNamespace(name="fake", version=lambda: "1", supports_sandbox_exec=lambda: True,
                             sandbox_exec=sandbox_exec)
    monkeypatch.setattr(doctor, "get_worker", lambda *args: worker)
    monkeypatch.setattr(doctor, "git", lambda *args: "base")
    monkeypatch.setattr(doctor, "create_worktree", lambda *args: SimpleNamespace(
        path=tmp_path, repo=tmp_path, branch="orch/probe"))
    monkeypatch.setattr(doctor, "remove_worktree", lambda *args, **kwargs: None)
    monkeypatch.setattr(doctor, "_untracked", lambda *args: [])

    def release() -> None:
        if not built.wait(3):
            abort.set()
            return
        time.sleep(0.15)
        if cancel:
            abort.set()
        else:
            owner.__exit__(None, None, None)

    with owner:
        thread = threading.Thread(target=release)
        thread.start()
        try:
            report = doctor.run_doctor(config, project.name, abort=abort)
        finally:
            thread.join(timeout=4)
    assert calls == ([build] if cancel else [build, smoke])
    tests = next(check for check in report.checks if check.name == "sandbox_tests")
    assert tests.status == ("fail" if cancel else "ok")
    assert tests.duration_s is not None and tests.duration_s >= 0.1
    assert not path.exists()
