from collections.abc import Callable
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest

from orch import cli, scheduler
from orch.config import Config, Limits, Profile, Project, Routing, ServerConfig
from orch.events import EventLog
from orch.quota import block_worker, clear_worker
from orch.states import State
from orch.store import StoreError, TaskRecord, TaskStore
from orch.taskspec import parse_task_text


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    config = Config(
        path=tmp_path / "orch.yaml", server=ServerConfig(data_dir=tmp_path / "data"),
        workers={}, profiles={"default": Profile("default", "fake", "low")}, ab_set=[],
        routing=Routing([], "default"), limits=Limits(max_parallel_workers=2),
        projects={"demo": Project("demo", tmp_path, "main", tmp_path / "worktrees")},
    )
    monkeypatch.setattr(cli, "load_config", lambda path: config)
    return config


@pytest.fixture
def store(config: Config) -> TaskStore:
    return TaskStore(config.server.data_dir)


def queued(store: TaskStore, task_id: str, dependencies: tuple[str, ...] = ()) -> TaskRecord:
    spec = parse_task_text(
        f"---\nid: {task_id}\nproject: demo\ntitle: Test\n"
        f"depends_on: {json.dumps(dependencies)}\n---\nDo the task.\n"
    )
    record = store.create(spec, "default")
    record.transition(State.QUEUED)
    return record


class FakeDrivers:
    def __init__(self) -> None:
        self.launched: list[str] = []
        self.live: set[int] = set()

    def launch(self, record: TaskRecord) -> int:
        self.launched.append(record.id)
        pid = 10000 + len(self.launched)
        self.live.add(pid)
        record.update(pid=pid)
        return pid

    def alive(self, record: TaskRecord, *, ignore_pid: int | None = None) -> bool:
        pid = record.meta.get("pid")
        return pid != ignore_pid and pid in self.live


@pytest.fixture
def drivers(monkeypatch: pytest.MonkeyPatch) -> FakeDrivers:
    drivers = FakeDrivers()
    monkeypatch.setattr(scheduler, "driver_alive", drivers.alive)
    monkeypatch.setattr(cli, "driver_alive", drivers.alive)
    monkeypatch.setattr(cli, "_launch_driver", lambda config, record: drivers.launch(record))
    return drivers


def test_limit_and_freed_slot(config: Config, store: TaskStore, drivers: FakeDrivers) -> None:
    for task_id in ("A", "B", "C"):
        queued(store, task_id)
    assert scheduler.schedule(config, store, drivers.launch) == ["A", "B"]
    assert not store.load("C").meta.get("pid")
    first = store.load("A")
    first.update(state=State.AWAITING_REVIEW.value)
    # Drivers in a finished state still occupy their slot until they exit.
    assert scheduler.schedule(config, store, drivers.launch) == []
    drivers.live.remove(first.meta["pid"])
    assert scheduler.schedule(config, store, drivers.launch) == ["C"]


@pytest.mark.parametrize("error", [StoreError("locked"), OSError("unavailable"), psutil.Error("process error")])
def test_skip_incomplete_recovery_for_one_pass(config: Config, store: TaskStore, drivers: FakeDrivers,
                                               monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
                                               error: Exception) -> None:
    task = queued(store, "rework")
    task.update(state=State.CHANGES_REQUESTED.value, pid=123, worktree=str(config.path.parent))
    passed = queued(store, "passed")
    passed.update(state=State.REVIEW_PASSED.value)
    passed.events.append("review", verdict="pass")
    queued(store, "ready")
    update = TaskRecord.update

    def fail_rework(record: TaskRecord, **fields: object) -> None:
        if record.id == task.id:
            raise error
        update(record, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(TaskRecord, "update", fail_rework)
        assert scheduler.schedule(config, store, drivers.launch) == ["ready"]
    assert drivers.launched == ["ready"]
    assert any(entry.levelname == "WARNING" and task.id in entry.getMessage() for entry in caplog.records)
    assert store.load(task.id).state == State.CHANGES_REQUESTED
    assert store.load(passed.id).state == State.AWAITING_HUMAN
    assert scheduler.schedule(config, store, drivers.launch) == [task.id]
    assert store.load(task.id).meta["driver_recoveries"] == 1


def test_repeated_driver_probe_error(config: Config, store: TaskStore, drivers: FakeDrivers,
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    task = queued(store, "rework")
    task.update(state=State.CHANGES_REQUESTED.value, pid=123)
    queued(store, "ready")
    queued(store, "waiting")

    def probe(record: TaskRecord, *, ignore_pid: int | None = None) -> bool:
        if record.id == task.id:
            raise psutil.Error("process unavailable")
        return drivers.alive(record, ignore_pid=ignore_pid)

    monkeypatch.setattr(scheduler, "driver_alive", probe)
    assert scheduler.schedule(config, store, drivers.launch) == ["ready"]


def test_quota_blocks_only_its_worker(config: Config, store: TaskStore, drivers: FakeDrivers) -> None:
    config.profiles["other"] = Profile("other", "fake", "low", worker="other")
    blocked = queued(store, "A")
    independent = queued(store, "B")
    independent.update(profile="other")
    now = datetime.now().astimezone()
    data_dir = config.server.data_dir
    block_worker(data_dir, "codex", now + timedelta(hours=1), "rate limited", "earlier")
    assert scheduler.schedule(config, store, drivers.launch) == ["B"]
    assert store.load(blocked.id).state == State.QUEUED and not store.load(blocked.id).meta.get("pid")

    assert clear_worker(data_dir, "codex")
    block_worker(data_dir, "codex", now - timedelta(seconds=1), "expired", "earlier")
    assert scheduler.schedule(config, store, drivers.launch) == ["A"]


def test_waiting_fifo_latest_entry_and_fallback(store: TaskStore) -> None:
    a, b, c, d = [queued(store, task_id) for task_id in ("A", "B", "C", "D")]
    b.update(state=State.CHANGES_REQUESTED.value)
    for record, timestamps in ((a, ["01", "05"]), (b, ["03"]), (c, ["03"])):
        record.events.path.write_text("".join(json.dumps({
            "type": "state", "to": record.state.value,
            "ts": f"2026-01-01T00:00:{second}+00:00",
        }) + "\n" for second in timestamps), encoding="utf-8")
    d.events.path.unlink()
    # Save explicitly because update() assigns its own timestamp.
    d.meta["updated"] = "2026-01-01T00:00:04+00:00"
    d._save()
    assert [r.id for r in scheduler.runnable(store)] == ["B", "C", "D", "A"]


def test_unreadable_events_skip_only_one_pass(config: Config, store: TaskStore, drivers: FakeDrivers,
                                              monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    blocked = queued(store, "blocked")
    queued(store, "ready")
    read = EventLog.read

    def locked_read(log: EventLog, types: set[str] | None = None) -> list[dict]:
        if log.task_id == blocked.id:
            raise PermissionError("events locked")
        return read(log, types)

    with monkeypatch.context() as patch:
        patch.setattr(EventLog, "read", locked_read)
        assert scheduler.schedule(config, store, drivers.launch) == ["ready"]
    assert drivers.launched == ["ready"]
    assert any(entry.levelname == "WARNING" and blocked.id in entry.getMessage() for entry in caplog.records)
    assert scheduler.schedule(config, store, drivers.launch) == [blocked.id]


def test_dependencies_and_unreadable_spec(store: TaskStore) -> None:
    dependency = queued(store, "dep")
    dependency.update(state=State.FAILED.value)
    queued(store, "waiting", ("dep",))
    queued(store, "missing", ("absent",))
    broken = queued(store, "broken")
    (broken.dir / "task.md").write_text("invalid", encoding="utf-8")
    assert scheduler.runnable(store) == []
    dependency.update(state=State.APPROVED.value)
    assert scheduler.runnable(store) == []
    missing = store.load("missing")
    missing.update(ignore_deps=True)  # submit --ignore-deps
    assert [r.id for r in scheduler.runnable(store)] == ["missing"]
    dependency.update(state=State.MERGED.value)
    assert sorted(r.id for r in scheduler.runnable(store)) == ["missing", "waiting"]


def test_ignore_pid(config: Config, store: TaskStore, drivers: FakeDrivers) -> None:
    config.limits.max_parallel_workers = 1
    first = queued(store, "A")
    pid = drivers.launch(first)
    first.update(state=State.AWAITING_REVIEW.value)
    queued(store, "B")
    assert [r.id for r in scheduler.active_drivers(store)] == ["A"]
    assert scheduler.active_drivers(store, ignore_pid=pid) == []
    assert scheduler.schedule(config, store, drivers.launch, ignore_pid=pid) == ["B"]


@pytest.mark.parametrize("command,expected", [
    (["python", "-m", "orch.cli", "_drive", "A"], True),
    (["python", "A"], False),
    (["python", "_drive", "another-task"], False),
    (["python", "_drive", "AA"], False),
])
def test_driver_identity(store: TaskStore, monkeypatch: pytest.MonkeyPatch,
                         command: list[str], expected: bool) -> None:
    record = queued(store, "A")
    record.update(pid=123)
    monkeypatch.setattr(scheduler.psutil, "pid_exists", lambda pid: True)
    monkeypatch.setattr(scheduler.psutil, "Process", lambda pid: SimpleNamespace(cmdline=lambda: command))
    assert scheduler.driver_alive(record) is expected
    assert not scheduler.driver_alive(record, ignore_pid=123)
    record.update(pid=None)
    assert not scheduler.driver_alive(record)


@pytest.mark.parametrize("error,expected", [
    (psutil.AccessDenied(123), True), (psutil.NoSuchProcess(123), False),
    (psutil.ZombieProcess(123), False),
])
def test_driver_process_errors(store: TaskStore, monkeypatch: pytest.MonkeyPatch,
                               error: Exception, expected: bool) -> None:
    record = queued(store, "A")
    record.update(pid=123)
    monkeypatch.setattr(scheduler.psutil, "pid_exists", lambda pid: True)

    def process(pid: int) -> None:
        raise error

    monkeypatch.setattr(scheduler.psutil, "Process", process)
    assert scheduler.driver_alive(record) is expected
    monkeypatch.setattr(scheduler.psutil, "pid_exists", lambda pid: False)
    assert not scheduler.driver_alive(record)


def test_launch_failure_keeps_slot_available(config: Config, store: TaskStore,
                                            drivers: FakeDrivers) -> None:
    for task_id in ("A", "B", "C"):
        queued(store, task_id)

    def launch(record: TaskRecord) -> int:
        if record.id == "A":
            raise RuntimeError("launch failed")
        return drivers.launch(record)

    assert scheduler.schedule(config, store, launch) == ["B", "C"]
    assert store.load("A").events.read({"error"})[-1]["message"] == "launch failed"
    assert store.load("A").state == State.QUEUED


def test_launch_error_with_unwritable_events(config: Config, store: TaskStore, drivers: FakeDrivers,
                                             monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    config.limits.max_parallel_workers = 1
    first = queued(store, "first")
    queued(store, "ready")
    append = Mock(side_effect=OSError("events locked"))

    def launch(record: TaskRecord) -> int:
        if record.id == first.id:
            monkeypatch.setattr(record.events, "append", append)
            raise RuntimeError("driver unavailable")
        return drivers.launch(record)

    assert scheduler.schedule(config, store, launch) == ["ready"]
    append.assert_called_once_with("error", message="driver unavailable")
    assert any(entry.levelname == "WARNING" and first.id in entry.getMessage()
               and "driver unavailable" in entry.getMessage() and "events locked" in entry.getMessage()
               for entry in caplog.records)


def test_lock_contention(tmp_path: Path) -> None:
    with scheduler.SchedulerLock(tmp_path) as first:
        assert first.acquired
        started = time.monotonic()
        with scheduler.SchedulerLock(tmp_path, timeout=0.08) as second:
            assert not second.acquired
        assert time.monotonic() - started >= 0.08
        assert first.path.read_text(encoding="utf-8") == str(os.getpid())
    assert not first.path.exists()


@pytest.mark.parametrize("owner,age,acquired", [
    ("987654321", 0, True), ("invalid", 61, True), ("invalid", 0, False),
    ("", 61, True), ("\ufeff987654321", 0, True),
])
def test_stale_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                    owner: str, age: int, acquired: bool) -> None:
    path = tmp_path / "scheduler.lock"
    path.write_text(owner, encoding="utf-8")
    os.utime(path, (time.time() - age, time.time() - age))
    monkeypatch.setattr(scheduler.psutil, "pid_exists", lambda pid: False)
    with scheduler.SchedulerLock(tmp_path, timeout=0.08) as lock:
        assert lock.acquired is acquired


def test_release_preserves_new_owner(tmp_path: Path) -> None:
    with scheduler.SchedulerLock(tmp_path) as lock:
        lock.path.write_text("987654321", encoding="utf-8")
    assert lock.path.read_text(encoding="utf-8") == "987654321"


def test_lock_retries_permission_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = scheduler.os.open
    calls = 0

    def opening(path: Path, flags: int, mode: int) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PermissionError("delete pending")
        return original(path, flags, mode)

    monkeypatch.setattr(scheduler.os, "open", opening)
    with scheduler.SchedulerLock(tmp_path, timeout=0.2) as lock:
        assert lock.acquired and calls == 2


def test_schedule_reads_after_lock(config: Config, store: TaskStore, drivers: FakeDrivers,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
    config.limits.max_parallel_workers = 1
    queued(store, "A")
    queued(store, "B")

    class RacingLock(scheduler.SchedulerLock):
        def __enter__(self) -> "RacingLock":
            super().__enter__()
            drivers.launch(store.load("A"))
            return self

    monkeypatch.setattr(scheduler, "SchedulerLock", RacingLock)
    assert scheduler.schedule(config, store, drivers.launch) == []
    assert drivers.launched == ["A"]


def test_schedule_lock_unavailable(config: Config, store: TaskStore, drivers: FakeDrivers,
                                   monkeypatch: pytest.MonkeyPatch) -> None:
    queued(store, "A")
    lock_class = scheduler.SchedulerLock
    with lock_class(config.server.data_dir):
        monkeypatch.setattr(scheduler, "SchedulerLock", lambda path: lock_class(path, timeout=0.01))
        assert scheduler.schedule(config, store, drivers.launch) == []
    assert drivers.launched == []


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("command", ["submit", "review"])
def test_cli_waiting(config: Config, store: TaskStore, drivers: FakeDrivers,
                     tmp_path: Path, capsys: pytest.CaptureFixture[str],
                     command: str, as_json: bool) -> None:
    for task_id in ("A", "B"):
        drivers.launch(queued(store, task_id))
    if command == "submit":
        path = tmp_path / "task.md"
        path.write_text("---\nid: C\nproject: demo\ntitle: Task\n---\nWork.", encoding="utf-8")
        args = ["submit", str(path)]
        expected_state = "queued"
    else:
        record = queued(store, "C")
        record.update(state=State.AWAITING_REVIEW.value)
        comments = tmp_path / "comments.md"
        comments.write_text("Fix the edge case.", encoding="utf-8")
        args = ["review", "C", "--request-changes", str(comments)]
        expected_state = "changes_requested"
    assert cli.main(["--config", str(config.path), *args, *(["--json"] if as_json else [])]) == 0
    output = capsys.readouterr().out
    if as_json:
        assert json.loads(output) == {"id": "C", "state": expected_state, "pid": None,
                                     "waiting": True, "busy": 2, "limit": 2}
    else:
        assert output.strip() == f"C: {expected_state} (waiting for a worker slot, 2/2 busy)"
    if command == "submit":
        assert Path(store.load("C").meta["repo"]) == config.project("demo").repo.resolve()
    assert store.load("C").state.value == expected_state
    assert not store.load("C").meta.get("pid")
    assert drivers.launched == ["A", "B"]


@pytest.mark.parametrize("as_json", [False, True])
def test_cli_schedule(config: Config, store: TaskStore, drivers: FakeDrivers,
                       capsys: pytest.CaptureFixture[str], as_json: bool) -> None:
    queued(store, "A")
    args = ["--config", str(config.path), "schedule", *(["--json"] if as_json else [])]
    for launched in (["A"], []):
        assert cli.main(args) == 0
        output = capsys.readouterr().out
        if as_json:
            assert json.loads(output) == {"launched": launched, "busy": 1, "limit": 2}
        else:
            assert output.strip() == f"{'A' if launched else 'nothing to launch'} (1/2 busy)"


def test_cli_status_waiting(config: Config, store: TaskStore, drivers: FakeDrivers,
                            capsys: pytest.CaptureFixture[str]) -> None:
    drivers.launch(queued(store, "A"))
    queued(store, "B")
    c = queued(store, "C")
    c.update(state=State.CHANGES_REQUESTED.value)
    assert cli.main(["--config", str(config.path), "status"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "ID\tSTATE\tPROFILE\tROUND\tUPDATED\tWAITING"
    assert lines[1].endswith("\t-")
    assert all(line.endswith("\tWAITING") for line in lines[2:])


@pytest.mark.parametrize("outcome,expected", [("success", 0), ("failure", 1), ("exception", 1)])
@pytest.mark.parametrize("schedule_error", [False, True])
def test_drive_always_schedules(config: Config, store: TaskStore, monkeypatch: pytest.MonkeyPatch,
                                capsys: pytest.CaptureFixture[str], outcome: str, expected: int,
                                schedule_error: bool) -> None:
    record = queued(store, "A")
    record.update(pid=os.getpid())
    ignored: list[int | None] = []

    def drive(config: Config, record: TaskRecord) -> TaskRecord:
        record.update(state=State.AWAITING_REVIEW.value if outcome == "success" else State.FAILED.value)
        if outcome == "exception":
            raise RuntimeError("drive failed")
        return record

    def schedule(config: Config, store: TaskStore, launch: Callable[[TaskRecord], int], *,
                 ignore_pid: int | None = None) -> list[str]:
        ignored.append(ignore_pid)
        if schedule_error:
            raise RuntimeError("scheduler failed")
        return []

    monkeypatch.setattr(cli, "drive_task", drive)
    monkeypatch.setattr(cli, "schedule", schedule)
    assert cli.main(["--config", str(config.path), "_drive", "A"]) == expected
    assert ignored == [os.getpid()]
    assert store.load("A").state == (State.AWAITING_REVIEW if outcome == "success" else State.FAILED)
    assert ("Scheduling failed: scheduler failed" in capsys.readouterr().err) is schedule_error


def test_project_limit_and_fifo(config: Config, store: TaskStore, drivers: FakeDrivers) -> None:
    config.project("demo").max_parallel_tasks = 1
    config.projects["other"] = Project("other", config.path.parent, "main", config.path.parent / "wt")
    queued(store, "A")
    blocked = queued(store, "B")
    original_events = blocked.events.read()
    other = store.create(parse_task_text("---\nid: C\nproject: other\ntitle: Other\n---\nWork."), "default")
    other.transition(State.QUEUED)
    queued(store, "D")
    assert scheduler.schedule(config, store, drivers.launch) == ["A", "C"]
    assert store.load("B").events.read() == original_events
    # A live driver from a prior pass still occupies the project's slot.
    drivers.live.remove(store.load("C").meta["pid"])
    other = store.load("C")
    other.update(state=State.AWAITING_REVIEW.value)
    assert scheduler.schedule(config, store, drivers.launch) == []
    drivers.live.remove(store.load("A").meta["pid"])
    first = store.load("A")
    first.update(state=State.AWAITING_REVIEW.value)
    assert scheduler.schedule(config, store, drivers.launch) == ["B"]
    assert [record.id for record in scheduler.runnable(store)] == ["D"]


def test_shared_data_directory(config: Config, store: TaskStore, drivers: FakeDrivers) -> None:
    repo = config.project("demo").repo
    queued(store, "A").update(project="cpp-app")
    queued(store, "B").update(repo=str(repo / "other"))
    queued(store, "C")
    queued(store, "D").update(repo=str(repo))
    queued(store, "E").update(repo=str(repo / "other"), state="changes_requested", pid=99999)
    assert scheduler.schedule(config, store, drivers.launch) == ["C", "D"]
    assert store.load("A").state == store.load("B").state == State.QUEUED
    assert store.load("E").state == State.CHANGES_REQUESTED
    assert not store.load("E").events.read({"error"})
