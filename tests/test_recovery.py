from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psutil
import pytest

from orch import cli, ops, pipeline, proc, recovery, scheduler
from orch.config import BuildSpec, Config, TestSpec as CommandTest
from orch.recovery import reconcile
from orch.states import State
from orch.store import StoreError, TaskRecord, TaskStore
from orch.worktree import git
from test_approve import ready
from test_pipeline import PipelineEnv, pipeline_env
from test_scheduler import FakeDrivers, config, drivers, queued, store


@pytest.mark.parametrize("verdict", ["pass", "changes_requested", None])
def test_reconcile_interrupted_pass(config: Config, store: TaskStore, verdict: str | None) -> None:
    task = queued(store, "T1")
    task.update(state="review_passed")
    if verdict:
        task.events.append("review", verdict="pass")
        task.events.append("review", verdict=verdict)
    passed = verdict == "pass"
    assert reconcile(config, store) == (["T1"] if passed else [])
    assert store.load(task.id).state == (State.AWAITING_HUMAN if passed else State.REVIEW_PASSED)
    assert reconcile(config, store) == []


@pytest.mark.parametrize("schedule", [False, True])
def test_locked_review_report(config: Config, store: TaskStore, drivers: FakeDrivers, schedule: bool) -> None:
    record = queued(store, "A")
    record.update(state=State.REVIEW_PASSED.value)
    record.events.append("review", verdict="pass")
    (record.dir / "report.md").mkdir()  # Make writes fail on every platform.
    queued(store, "B")
    if schedule:
        assert scheduler.schedule(config, store, drivers.launch) == ["B"]
    else:
        assert reconcile(config, store) == ["A"]
    assert store.load("A").state == State.AWAITING_HUMAN
    error, = record.events.read({"error"})
    assert "report.md" in error["message"]
    events = record.events.read()
    assert reconcile(config, store) == []
    assert record.events.read() == events


def test_reconcile_list_failure(config: Config, store: TaskStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "list", Mock(side_effect=StoreError("cannot list tasks")))
    with pytest.raises(StoreError, match="cannot list tasks"):
        reconcile(config, store)


def test_unwritable_legacy_task_does_not_block_schedule(config: Config, store: TaskStore, drivers: FakeDrivers,
                                                        monkeypatch: pytest.MonkeyPatch,
                                                        caplog: pytest.LogCaptureFixture) -> None:
    record = queued(store, "legacy")
    record.update(state=State.MERGED.value, merged=False)
    queued(store, "ready")
    update = TaskRecord.update

    def fail_migration(task: TaskRecord, **fields: Any) -> None:
        if task.id == record.id:
            raise StoreError("locked")
        update(task, **fields)

    monkeypatch.setattr(TaskRecord, "update", fail_migration)
    assert scheduler.schedule(config, store, drivers.launch) == ["ready"]
    assert "legacy" in caplog.text and "locked" in caplog.text


@pytest.mark.parametrize("use_branch", [False, True])
def test_detect_merge_and_schedule(ready: tuple, use_branch: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    env, record, wt = ready
    ops.approve(env.config, env.store, record.id, by="cli")
    env.config.project("demo").base_branch = "other"
    if use_branch:
        env.store.load(record.id).update(commit=None)
    dependent = queued(env.store, "dependent", (record.id,))
    env.config.limits.max_parallel_workers = 1
    clock = Mock(return_value=12.0)
    monkeypatch.setattr(recovery, "time", SimpleNamespace(monotonic=clock))
    probe = Mock(wraps=git)
    monkeypatch.setattr(recovery, "git", probe)
    launch = Mock(return_value=123)
    assert scheduler.schedule(env.config, env.store, launch) == []
    assert probe.called
    git(["merge", "--no-ff", "--no-edit", wt.branch], wt.repo)
    if not use_branch:
        git(["branch", "-D", wt.branch], wt.repo)
    probe.reset_mock()
    clock.return_value += 59
    assert scheduler.schedule(env.config, env.store, launch) == []
    probe.assert_not_called()
    clock.return_value += 1
    assert scheduler.schedule(env.config, env.store, launch) == [dependent.id]
    detected = env.store.load(record.id)
    assert detected.state == State.MERGED and detected.meta["merged"]
    assert detected.meta["merged_via"] == "detected"
    assert detected.meta["merge_commit"] == git(["rev-parse", "HEAD"], wt.repo).strip()
    event, = detected.events.read({"merge"})
    assert (event["source"], event["by"], event["commit"]) == ("detected", "auto", detected.meta["merge_commit"])
    # A hand merge happened somewhere orch cannot know; the base's current checkout is not it.
    assert event["merge_dir"] is None and detected.meta["merge_dir"] is None


@pytest.mark.parametrize("scenario", ["in_base", "unmerged", "no_commit", "manual"])
def test_migrate_legacy_approval(ready: tuple, scenario: str) -> None:
    env, record, wt = ready
    ops.approve(env.config, env.store, record.id, by="cli")
    record = env.store.load(record.id)
    record.update(state="merged", merged=False, manual=scenario == "manual")
    if scenario == "in_base":
        git(["merge", "--no-ff", "--no-edit", wt.branch], wt.repo)
    if scenario == "no_commit":
        record.update(commit=None)
    scheduler.schedule(env.config, env.store, lambda _: 0)
    record = env.store.load(record.id)
    assert bool(record.meta.get("r06_migrated")) == (scenario != "manual")
    if scenario == "unmerged":
        assert record.state == State.APPROVED and record.meta["merged"] is False
        event = record.events.read({"state"})[-1]
        assert (event["from"], event["to"], event["migrated"]) == ("merged", "approved", True)
    else:
        assert record.state == State.MERGED
        assert record.meta["merged"] == (scenario == "in_base")
    merges = record.events.read({"merge"})
    if scenario == "in_base":
        event, = merges
        assert (event["by"], event["source"], event["migrated"]) == ("auto", "detected", True)
    else:
        assert not merges
    prior = record.events.read()
    scheduler.schedule(env.config, env.store, lambda _: 0)
    assert env.store.load(record.id).meta == record.meta
    assert record.events.read() == prior


@contextmanager
def sleeper(*args: str) -> Iterator[subprocess.Popen]:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", *args])
    try:
        yield child
    finally:
        if child.poll() is None:
            proc.kill_tree(child.pid)
        child.wait(timeout=5)


@pytest.fixture
def dead_driver(tmp_path: Path, store: TaskStore) -> TaskRecord:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=5)
    record = queued(store, "A")
    record.transition(State.PREPARING)
    record.transition(State.CODING)
    record.update(pid=process.pid, session="session-A", worktree=str(tmp_path))
    return record


def test_driver_birth_time(store: TaskStore) -> None:
    record = queued(store, "A")
    with sleeper("_drive", record.id) as driver:
        created = psutil.Process(driver.pid).create_time()
        record.update(pid=driver.pid, pid_created=created)
        assert scheduler.driver_alive(record)
        record.update(pid_created=created - 2)
        assert not scheduler.driver_alive(record)


@pytest.mark.parametrize("created", [4.5, None])
def test_installer_blocks_only_its_task(config: Config, store: TaskStore, drivers: FakeDrivers,
                                        monkeypatch: pytest.MonkeyPatch, created: float | None) -> None:
    record = queued(store, "A")
    children = [{"role": "prepare", "pid": 123, "created": created}]
    record.transition(State.PREPARING)
    record.update(pid=456, pid_created=2.0, children=children, worktree=str(config.path.parent),
                  driver_recoveries=1)
    config.limits.auto_recover_driver = 3
    queued(store, "B")
    if created is None:
        process = Mock()
        process.is_running.return_value = True
        monkeypatch.setattr(psutil, "Process", Mock(return_value=process))
    else:
        monkeypatch.setattr(proc, "process_created", Mock(return_value=created))
        stop = Mock(side_effect=proc.ProcError("Still running after cleanup: 123, 789"))
        monkeypatch.setattr(proc, "stop_tree", stop)

    assert scheduler.schedule(config, store, drivers.launch) == ["B"]
    failed = store.load("A")
    assert failed.state == State.FAILED and failed.meta["driver_recoveries"] == 1
    assert failed.meta["pid"] is None and failed.meta["pid_created"] is None
    assert failed.meta["children"] == children
    assert not failed.events.read({"recovery"})
    error, state = failed.events.tail(2)
    assert error["type"] == "error" and error["reason"] == state["reason"] == "process_left"
    assert "123" in error["message"]
    if created is None:
        process.kill.assert_not_called()
    else:
        assert "789" in error["message"]
    events = failed.events.read()
    assert scheduler.schedule(config, store, drivers.launch) == []
    assert store.load("A").meta == failed.meta and failed.events.read() == events
    if created is not None:
        stop.assert_called_once_with(123, created=created)


def test_reconcile_cycle(config: Config, store: TaskStore, dead_driver: TaskRecord) -> None:
    record = dead_driver
    with sleeper() as owned, sleeper() as reused:
        record.update(children=[
            {"pid": owned.pid, "created": psutil.Process(owned.pid).create_time(), "role": "worker"},
            {"pid": reused.pid, "created": psutil.Process(reused.pid).create_time() - 10, "role": "build"},
            {"pid": reused.pid, "created": None, "role": "test"},
        ])
        assert reconcile(config, store) == [record.id]
        owned.wait(timeout=5)
        assert reused.poll() is None
    first = store.load(record.id)
    assert first.state == State.QUEUED
    assert first.meta["pid"] is None and first.meta["pid_created"] is None
    assert first.meta["children"] == [] and first.meta["driver_recoveries"] == 1
    assert first.meta["resume_mode"] == "verify"
    error, failed, reopened, recovery = first.events.tail(4)
    assert (error["type"], error["reason"], error["pid"], error["state"], error["killed"]) == (
        "error", "driver_died", record.meta["pid"], "coding", [owned.pid])
    assert (failed["from"], failed["to"], failed["reason"]) == ("coding", "failed", "driver_died")
    assert (reopened["from"], reopened["to"], reopened["auto"]) == ("failed", "queued", True)
    assert (recovery["type"], recovery["action"], recovery["reason"], recovery["previous_reason"],
            recovery["attempt"]) == ("recovery", "auto_reopen", "driver_died", "driver_died", 1)
    assert not first.events.read({"human"})
    assert "Automatic recoveries: 1 (last: driver_died)" in pipeline.build_report(first)
    assert reconcile(config, store) == []

    first.transition(State.PREPARING)
    assert reconcile(config, store) == [record.id]
    second = store.load(record.id)
    assert second.state == State.FAILED and second.meta["driver_recoveries"] == 1
    pipeline.reopen_task(second)
    assert second.meta["driver_recoveries"] == 0
    assert second.events.tail(1)[0]["type"] == "human"


@pytest.mark.parametrize("missing", ["worktree", "allowance"])
def test_no_reopen(config: Config, store: TaskStore, dead_driver: TaskRecord, missing: str) -> None:
    if missing == "allowance":
        config.limits.auto_recover_driver = 0
    else:
        dead_driver.update(**{missing: None})
    assert reconcile(config, store) == [dead_driver.id]
    assert store.load(dead_driver.id).state == State.FAILED
    assert not dead_driver.events.read({"recovery"})


def test_reconcile_missing_session_restarts(pipeline_env: PipelineEnv,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    record = pipeline.start_task(env.config, env.spec, env.store)
    record.transition(State.PREPARING)
    project = env.config.project("demo")
    wt = pipeline.create_worktree(project.repo, project.worktree_root, record.id, project.base_branch)
    record.update(repo=str(wt.repo), worktree=str(wt.path), branch=wt.branch, base_commit=wt.base_commit)
    (wt.path / "partial.txt").write_text("previous attempt", encoding="utf-8")
    assert reconcile(env.config, env.store) == [record.id]
    record = env.store.load(record.id)
    assert record.state == State.QUEUED and record.meta["resume_mode"] == "restart"
    assert record.events.read({"state"})[-1]["restart"]
    assert record.events.read({"recovery"})[-1]["attempt"] == 1
    pipeline.drive_task(env.config, record)
    call, = env.history()
    assert record.state == State.AWAITING_REVIEW and record.meta["session"]
    assert call["argv"][0:2] == ["exec", "--json"] and Path(call["cwd"]) == wt.path
    assert call["stdin"].startswith("The worktree may already contain partial changes")
    assert (wt.path / "partial.txt").read_text(encoding="utf-8") == "previous attempt"

def test_live_driver_and_launch(config: Config, store: TaskStore, dead_driver: TaskRecord) -> None:
    with sleeper("_drive", dead_driver.id) as driver:
        dead_driver.update(pid=driver.pid, pid_created=psutil.Process(driver.pid).create_time())
        assert reconcile(config, store) == []
    (dead_driver.dir / "driver.launch").touch()
    assert reconcile(config, store) == []
    assert store.load(dead_driver.id).meta == dead_driver.meta


def test_recheck(config: Config, store: TaskStore, dead_driver: TaskRecord,
                 monkeypatch: pytest.MonkeyPatch) -> None:
    with sleeper() as child:
        dead_driver.update(children=[{"role": "worker", "pid": child.pid,
                                      "created": psutil.Process(child.pid).create_time()}])
        kill_tree = proc.kill_tree

        def finish(pid: int, *, created: float) -> bool:
            dead_driver.transition(State.ABANDONED)
            return kill_tree(pid, created=created)

        monkeypatch.setattr(proc, "kill_tree", finish)
        assert reconcile(config, store) == []
        child.wait(timeout=5)
    assert store.load(dead_driver.id).state == State.ABANDONED
    assert not dead_driver.events.read({"error", "recovery"})


def test_schedule_recovers_and_launches(config: Config, store: TaskStore, dead_driver: TaskRecord) -> None:
    def launch(record: TaskRecord) -> int:
        assert (config.server.data_dir / "scheduler.lock").exists()
        assert record.state == State.QUEUED and record.meta["driver_recoveries"] == 1
        return 123

    assert scheduler.schedule(config, store, launch) == [dead_driver.id]


@pytest.mark.parametrize("lock_error", [False, True])
def test_wait_for_slot(config: Config, store: TaskStore, monkeypatch: pytest.MonkeyPatch,
                       capsys: pytest.CaptureFixture[str], lock_error: bool) -> None:
    record = queued(store, "waiting", ("missing",))
    calls = []
    schedule = scheduler.schedule

    def attempt(*args: Any, **kwargs: Any) -> list[str]:
        calls.append(True)
        if lock_error:
            raise scheduler.SchedulerError("lock timed out")
        return schedule(*args, **kwargs)

    monkeypatch.setattr(cli, "schedule", attempt)
    assert cli.main(["--config", str(config.path), "wait", record.id,
                     "--interval", "0.02", "--timeout", "0.06"]) == 5
    assert calls and store.load(record.id).state == State.QUEUED
    assert ("lock timed out" in capsys.readouterr().err) == lock_error


def test_status_and_wait_dead(config: Config, store: TaskStore, dead_driver: TaskRecord,
                              capsys: pytest.CaptureFixture[str]) -> None:
    config.limits.auto_recover_driver = 0
    args = ["--config", str(config.path)]
    assert cli.main([*args, "status"]) == 0
    assert capsys.readouterr().out.rstrip().endswith("\tDEAD")
    assert store.load(dead_driver.id).state == State.CODING
    assert cli.main([*args, "wait", dead_driver.id, "--timeout", "0"]) == 3
    assert "driver_died" in capsys.readouterr().out


def test_streaming_spawn(tmp_path: Path) -> None:
    pids = []
    caller = threading.get_ident()

    def spawned(pid: int) -> None:
        assert threading.get_ident() == caller and psutil.pid_exists(pid)
        pids.append(pid)

    # The Windows venv launcher may own a separate interpreter process.
    result = proc.run_streaming([sys.executable, "-c", "pass"], cwd=tmp_path,
                                stdin_text=None, timeout_s=5, on_spawn=spawned)
    assert result.exit_code == 0 and len(pids) == 1


def test_streaming_drains_output(tmp_path: Path) -> None:
    lines = []
    result = proc.run_streaming([sys.executable, "-c", "for i in range(3000): print(i)"],
                                cwd=tmp_path, stdin_text=None, timeout_s=10,
                                on_stdout_line=lines.append)
    assert result.exit_code == 0 and [int(line) for line in lines] == list(range(3000))


def test_session_survives_worker_exception(pipeline_env: PipelineEnv,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env

    def turn(*args: Any, **kwargs: Any) -> None:
        with sleeper() as child:
            kwargs["on_spawn"](child.pid)
            kwargs["on_event"]({"kind": "session", "session": "early"})
            meta = env.store.load("T1").meta
            assert meta["session"] == "early"
            assert meta["children"] == [{"pid": child.pid, "created": psutil.Process(child.pid).create_time(),
                                         "role": "worker"}]
            raise RuntimeError("interrupted turn")

    monkeypatch.setattr("orch.workers.codex.CodexWorker.run_turn", turn)
    with pytest.raises(RuntimeError, match="interrupted turn"):
        env.run()
    meta = env.store.load("T1").meta
    assert meta["session"] == "early" and meta["children"] == []


def test_foreground_driver_survives_schedule(pipeline_env: PipelineEnv,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    from orch.workers.codex import CodexWorker

    original = CodexWorker.run_turn

    def turn(worker: CodexWorker, *args: Any, **kwargs: Any) -> Any:
        record = env.store.load("T1")
        assert record.state == State.CODING and scheduler.driver_alive(record)
        assert scheduler.schedule(env.config, env.store, lambda candidate: pytest.fail(candidate.id)) == []
        assert env.store.load(record.id).state == State.CODING
        return original(worker, *args, **kwargs)

    monkeypatch.setattr(CodexWorker, "run_turn", turn)
    assert env.run().state == State.AWAITING_REVIEW


def test_tracking_each_command(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    project.build = BuildSpec(env.command)
    project.tests = [CommandTest(name, env.command) for name in ("first", "second")]
    updates = []
    caller = threading.get_ident()
    update = TaskRecord.update

    def observe(record: TaskRecord, **fields: Any) -> None:
        assert threading.get_ident() == caller
        update(record, **fields)
        # The initial empty list is written before the task is published.
        if "children" in fields and (fields["children"] or updates):
            children = env.store.load(record.id).meta["children"]
            if children:
                child, = children
                assert psutil.Process(child["pid"]).create_time() == child["created"]
                updates.append(child["role"])
            elif updates:
                updates.append(None)

    monkeypatch.setattr(TaskRecord, "update", observe)
    record = env.run()
    assert record.state == State.AWAITING_REVIEW
    assert updates == ["sandbox_preflight", None, "worker", None, "build", None,
                       "first", None, "second", None]


@pytest.mark.parametrize("phase", ["before", "during", "after"])
def test_reconcile_orphaned_rework_prepare(config: Config, store: TaskStore, dead_driver: TaskRecord,
                                           monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    record = dead_driver
    record.transition(State.AWAITING_REVIEW)
    config.limits.auto_recover_driver = 2
    record.update(driver_recoveries=1)
    # The first driver died after publishing its reviewable state.
    ops.review(config, store, record.id, verdict="changes_requested", comments="Fix demo", by="api")
    stop = Mock()
    monkeypatch.setattr(proc, "stop_tree", stop)
    assert reconcile(config, store) == []
    children = [{"role": "prepare", "pid": 123, "created": 4.5}] if phase == "during" else []
    for attempt in range(3):
        record = store.load(record.id)
        assert record.state == State.CHANGES_REQUESTED and record.meta["review_pending"]
        assert record.meta["driver_recoveries"] == attempt and not record.meta["pid"]
        record.update(pid=456, children=children)
        if phase == "after":
            record.events.append("prepare", round=attempt + 1, ok=True)
        monkeypatch.setattr(scheduler, "driver_alive", lambda *args, **kwargs: True)
        assert reconcile(config, store) == []
        stop.assert_not_called()
        monkeypatch.setattr(scheduler, "driver_alive", lambda *args, **kwargs: False)
        assert reconcile(config, store) == [record.id]
        if children:
            stop.assert_called_once_with(123, created=4.5)
            stop.reset_mock()
        assert reconcile(config, store) == []
    recovered = store.load(record.id)
    assert recovered.state == State.FAILED and recovered.meta["driver_recoveries"] == 2
    assert recovered.events.read({"state"})[-1]["reason"] == "driver_died"
    assert recovered.meta["pid"] is None and not recovered.meta["children"]


def test_ignore_integrating(ready: tuple) -> None:
    env, record, wt = ready
    ops.approve(env.config, env.store, record.id, by="cli")
    record.update(integrating={"branch": "main"})
    git(["merge", "--ff-only", wt.branch], wt.repo)
    recovery.detect_manual_merges(env.config, env.store)
    assert env.store.load(record.id).state == State.APPROVED
    assert not record.events.read({"merge"})


@pytest.mark.parametrize("survivor", ["child", "parent"])
def test_kill_tree_reports_survivors(monkeypatch: pytest.MonkeyPatch, survivor: str) -> None:
    child = Mock()
    parent = Mock()
    parent.children.return_value = [child]
    parent.create_time.return_value = 42
    monkeypatch.setattr(psutil, "Process", Mock(return_value=parent))
    wait = Mock(return_value=([], [parent if survivor == "parent" else child]))
    monkeypatch.setattr(psutil, "wait_procs", wait)
    assert not proc.kill_tree(123, created=42)
    wait.assert_called_once_with([child, parent], timeout=1)


def test_recover_rework_before_and_after_delivery(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    record = env.run()
    ops.review(env.config, env.store, record.id, verdict="changes_requested", comments="Fix demo", by="api")
    record = env.store.load(record.id)
    record.transition(State.CODING)
    env.config.limits.auto_recover_driver = 2
    assert reconcile(env.config, env.store) == [record.id]
    record = env.store.load(record.id)
    assert record.meta["resume_mode"] == "rework"
    update = TaskRecord.update

    class Interrupted(BaseException):
        pass

    def after_turn(task: TaskRecord, **fields: Any) -> None:
        update(task, **fields)
        if fields.get("review_pending") is False:
            assert "session" in fields and fields["tokens_billable"] == 206
            raise Interrupted

    with monkeypatch.context() as mp, pytest.raises(Interrupted):
        mp.setattr(TaskRecord, "update", after_turn)
        pipeline.drive_task(env.config, record)
    assert record.state == State.CODING and not record.meta["review_pending"]
    assert reconcile(env.config, env.store) == [record.id]
    record = env.store.load(record.id)
    assert record.meta["resume_mode"] == "verify" and record.meta["driver_recoveries"] == 2
    pipeline.drive_task(env.config, record)
    assert record.state == State.AWAITING_REVIEW
    first, second = env.history()
    assert "Fix demo" in second["stdin"] and "Fix demo" not in first["stdin"]
