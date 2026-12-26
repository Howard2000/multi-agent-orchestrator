"""Read-only projections over real temporary task stores."""

from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from http.client import HTTPConnection
import io
import json
from pathlib import Path
import subprocess
import sys
from threading import Thread
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import psutil
import pytest

from orch import autopilot, integration
from orch.events import EventLog
from orch.config import ClaudeCodeConfig, CodexConfig, Config, Limits, Profile, Project, Routing, ServerConfig
from orch.plan.model import PlanError
from orch.proc import command_digest
from orch.quota import block_worker
from orch.states import State
from orch.store import TaskRecord, TaskStore
from orch.taskspec import TaskSpec
from orch.web import api, server
from orch.web.sse import EventStream, decode_token, encode_token
from test_autopilot import Scenario, change_restart_config, dead_run, scenario
from test_pipeline import pipeline_env


@pytest.fixture
def config(tmp_path: Path) -> Config:
    project = Project("demo", tmp_path / "repo", "main", tmp_path / "wt", planning_dir=tmp_path)
    return Config(tmp_path / "orch.yaml", ServerConfig(data_dir=tmp_path / "data"),
                  {}, {}, [], Routing([], "default"), Limits(token_budget_per_task=100), {"demo": project})


def create_task(store: TaskStore, task_id: str = "T-001") -> TaskRecord:
    return store.create(TaskSpec(task_id, "demo", "Example", [], None, [], [], "Body", None), "default")


def test_config_and_summaries(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from orch import store as store_module

    timestamp = "2026-11-10T15:00:00+00:00"
    monkeypatch.setattr(store_module, "now_iso", lambda: timestamp)
    store = TaskStore(config.server.data_dir)
    failed = create_task(store)
    failed.transition(State.FAILED, reason="timeout")
    failed.events.append("audit", violations=["forbidden path"])
    failed.update(tokens_billable=101, review_rounds=2)
    timestamp = "2026-11-10T16:00:00+00:00"
    stalled = create_task(store, "T-002")
    stalled.update(state="coding")
    waiting = create_task(store, "T-003")
    waiting.transition(State.QUEUED)
    human = create_task(store, "T-004")
    human.update(state="awaiting_human")
    live = create_task(store, "T-005")
    live.transition(State.QUEUED)
    review = create_task(store, "T-006")
    review.update(state="awaiting_review")
    merged = create_task(store, "T-007")
    merged.update(state="merged")
    monkeypatch.setattr(api, "driver_alive", lambda record: record.id == live.id)
    summaries = api.list_tasks(config, store)
    assert [s["updated"] for s in summaries] == sorted([s["updated"] for s in summaries], reverse=True)
    by_id = {item["id"]: item for item in summaries}
    assert by_id[failed.id]["alerts"] == ["failed:timeout", "audit", "budget"]
    assert by_id[failed.id]["review_rounds"] == 2
    assert [item["id"] for item in summaries if item["driver_dead"]] == [stalled.id]
    assert by_id[stalled.id]["alerts"] == ["stalled"]
    assert by_id[waiting.id]["waiting"] and not by_id[waiting.id]["alerts"]
    assert by_id[human.id]["alerts"] == ["needs_human"]
    assert by_id[live.id]["driver_alive"] and not by_id[live.id]["waiting"]
    assert not by_id[live.id]["alerts"]
    assert not by_id[review.id]["alerts"] and not by_id[merged.id]["alerts"]
    result = api.get_config(config)
    assert result["projects"] == ["demo"]
    assert result["data_dir"] == str(config.server.data_dir)
    assert result["limits"]["token_budget_per_task"] == 100
    assert "workers" not in result


def test_budget_alert_uses_stored_limit_under_unlimited_defaults(config: Config) -> None:
    config.limits = Limits()
    store = TaskStore(config.server.data_dir)
    unlimited = create_task(store)
    unlimited.update(state="awaiting_review", tokens_billable=500000, token_budget_per_task=None)
    prior = create_task(store, "T-002")
    prior.update(state="awaiting_review", tokens_billable=500000, token_budget_per_task=400000)
    alerts = {row["id"]: row["alerts"] for row in api.list_tasks(config, store)}
    assert alerts == {unlimited.id: [], prior.id: ["budget"]}


def test_quota_until_for_queued_and_live_waiting_tasks(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    config.profiles["default"] = Profile("default", "fake", "low")
    store = TaskStore(config.server.data_dir)
    queued = create_task(store, "queued")
    queued.transition(State.QUEUED)
    live = create_task(store, "live")
    live.update(state="coding")
    dead = create_task(store, "dead")
    dead.update(state="coding")
    until = datetime.now().astimezone() + timedelta(hours=1)
    block_worker(config.server.data_dir, "codex", until, "rate limit reached", live.id)
    for record in (live, dead):
        record.events.append("quota", round=1, phase="wait", worker="codex")
    monkeypatch.setattr(api, "driver_alive", lambda record: record.id == live.id)

    def deadlines() -> dict:
        return {row["id"]: row["quota_until"] for row in api.list_tasks(config, store)}

    assert deadlines() == {"queued": until.isoformat(), "live": until.isoformat(), "dead": None}
    assert api.slots(config, store)["quota"] == [
        {"worker": "codex", "until": until.isoformat(), "message": "rate limit reached", "task": live.id},
    ]
    live.events.append("quota", round=1, phase="resume", worker="codex")
    assert deadlines()["live"] is None


def test_detail_events_and_files(config: Config) -> None:
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    assert api.task_detail(store, record.id)["report"] is None
    record.round_path(1, "result.md").write_text("\ufeffhello", encoding="utf-8")
    reviews = record.dir / "reviews"
    reviews.mkdir()
    (reviews / "r1.md").write_bytes(b"review\xff")
    (record.dir / "report.md").write_text("report", encoding="utf-8")
    record.update(worktree=str(config.server.data_dir))
    detail = api.task_detail(store, record.id)
    assert detail["report"] == "report" and detail["has_worktree"]
    assert detail["rounds"] == ["r1.result.md"] and detail["reviews"] == ["r1.md"]
    assert detail["meta"]["id"] == record.id
    assert api.task_file(store, record.id, "rounds", "r1.result.md") == "hello"
    assert api.task_file(store, record.id, "reviews", "r1.md") == "review\ufffd"
    record.events.append("audit", violations=[])
    with record.events.path.open("a", encoding="utf-8") as stream:
        stream.write("invalid json\n[]\n")
    record.events.append("review", verdict="pass")
    result = api.task_events(store, record.id, after=1, types={"review"})
    assert result["next"] == 5
    assert [event["type"] for event in result["events"]] == ["review"]
    assert not api.task_events(store, record.id, after=5)["events"]
    record.round_path(2, "log").write_bytes(b"a" * (api.FILE_LIMIT + 1))
    truncated = api.task_file(store, record.id, "rounds", "r2.log")
    assert truncated == "a" * api.FILE_LIMIT + api.TRUNCATED


def test_check_activity_and_filters(config: Config) -> None:
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    record.update(round=2)
    expected = []
    for raw, check, summary in [
        ({"type": "build", "errors": [], "exit": 1},
         {"type": "check", "name": "build", "issues": [], "exit": 1}, "build failed"),
        ({"type": "test", "name": "unit", "ok": False, "timed_out": True},
         {"type": "check", "name": "unit", "ok": False, "timed_out": True}, "unit failed (timed out)"),
        ({"type": "check", "name": "lint", "ok": True},
         {"type": "check", "name": "lint", "ok": True}, "lint passed"),
    ]:
        with record.events.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({**raw, "round": 2}) + "\n")
        expected.append({**check, "round": 2})
        assert api._last_activity(record) == {"ts": None, "type": "check", "kind": None, "summary": summary}
    for name in ("build", "test", "check"):
        assert api.task_events(store, record.id, types={name}) == {"events": expected, "next": 4}


def test_checking_is_running(config: Config) -> None:
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    record.update(state="checking", round=1, session="s1")
    session, = api.task_sessions(store, record.id)
    assert session["session"] == "s1" and session["running"]
    task, = api.list_tasks(config, store)
    assert task["driver_dead"] and "stalled" in task["alerts"]


@pytest.mark.parametrize("turn_type,activity_type", [("codex", "codex_event"), ("agent_turn", "agent_event")])
def test_worker_log_projections(config: Config, turn_type: str, activity_type: str) -> None:
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    record.update(round=1)
    turn = {"type": "agent_turn", "round": 1, "session": "s1", "tokens_in": 11, "tokens_out": 3}
    activity = {"type": "agent_event", "round": 1, "kind": "command", "cmd": "git status"}
    path = record.events.path
    path.write_text(json.dumps({**turn, "type": turn_type}) + "\ninvalid\n[]\n"
                    + json.dumps({**activity, "type": activity_type}) + "\n", encoding="utf-8")

    assert api.task_events(store, record.id) == {"events": [turn, activity], "next": 4}
    for name in ("codex", "agent_turn"):
        assert api.task_events(store, record.id, types={name}) == {"events": [turn], "next": 4}
    assert api.task_sessions(store, record.id) == [
        {"session": "s1", "rounds": [1], "first_ts": None, "last_ts": None, "profiles": [],
         "restarted": False, "running": False, "path": None},
    ]
    assert api._last_activity(record) == {"ts": None, "type": "agent_event", "kind": "command",
                                          "summary": "$ git status"}
    with api._turn_lock:
        assert api._read_turns(path) == [{"round": 1, "tokens": 14, "duration_s": None, "ok": None}]

    stream = EventStream(store.tasks_dir, since=encode_token({record.id: 0}))
    first, last = stream.poll()
    assert first[1] == {"task": record.id, "line": 1, "event": turn}
    assert last[1] == {"task": record.id, "line": 4, "event": activity}
    assert decode_token(first[0]) == {record.id: 1}
    assert decode_token(last[0]) == {record.id: 4}
    assert list(EventStream(store.tasks_dir, since=first[0]).poll()) == [last]


@pytest.mark.parametrize("name", ["..", ".", "../meta.json", "a/b", "a\\b", "C:foo", "bad name"])
def test_file_validation(config: Config, name: str) -> None:
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    with pytest.raises(api.APIError) as caught:
        api.task_file(store, record.id, "rounds", name)
    assert caught.value.status == 400


def test_missing_and_invalid(config: Config) -> None:
    store = TaskStore(config.server.data_dir)
    for task_id, status in [("../secret", 400), ("missing", 404)]:
        with pytest.raises(api.APIError) as caught:
            api.task_detail(store, task_id)
        assert caught.value.status == status
    with pytest.raises(api.APIError) as caught:
        api.project_progress(config, "unknown")
    assert caught.value.status == 404
    record = create_task(store)
    with pytest.raises(api.APIError, match="after"):
        api.task_events(store, record.id, after=-1)
    with pytest.raises(api.APIError) as caught:
        api.task_diff(config, store, record.id)
    assert caught.value.status == 404
    with pytest.raises(api.APIError) as caught:
        api.task_file(store, record.id, "rounds", "missing.md")
    assert caught.value.status == 404


def test_progress_and_gantt(config: Config) -> None:
    project = config.project("demo")
    project.plan_path.parent.mkdir()
    project.plan_path.write_text("project: demo\nmilestones: []\ntasks:\n"
                                 "  - {id: T-001, start: 2026-11-01, days: 2}\n", encoding="utf-8")
    record = create_task(TaskStore(config.server.data_dir))
    record.transition(State.QUEUED)
    record.transition(State.PREPARING)
    progress = api.project_progress(config, "demo")
    task = progress["tasks"][0]
    assert task["planned_start"] == "2026-11-01"
    assert "T" in task["actual_start"]
    assert datetime.fromisoformat(task["actual_start"])
    gantt = api.project_progress(config, "demo", as_gantt=True)
    assert gantt["rows"][0]["planned_end"] == "2026-11-02"
    assert json.loads(json.dumps(progress)) == progress
    project.plan_path.write_text("project: wrong\n", encoding="utf-8")
    with pytest.raises(PlanError):
        api.project_progress(config, "demo")


def test_removed_worktree_uses_capped_approved_patch(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    saved = record.dir / "approved.patch"
    record.update(worktree=str(record.dir / "gone"), patch=str(saved))
    with pytest.raises(api.APIError) as caught:
        api.task_diff(config, store, record.id)
    assert caught.value.status == 404
    saved.write_text("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -0,0 +1 @@\n+accepted\n",
                     encoding="utf-8-sig", newline="")
    assert api.task_diff(config, store, record.id).endswith("+accepted\n")
    # stat=True summarises the saved patch like `git diff --stat` (the board asks for it).
    assert api.task_diff(config, store, record.id, stat=True).splitlines() == [
        " x.py | 1 +", " 1 files changed, 1 insertions(+), 0 deletions(-)"]
    monkeypatch.setattr(api, "FILE_LIMIT", 6)
    assert api.task_diff(config, store, record.id) == "dif" + api.TRUNCATED  # cap includes the BOM


def test_diff_uses_cli_exclusions(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from orch import cli

    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    record.update(worktree=str(record.dir), branch="orch/test", base_commit="base",
                  validation_outputs=["validation.txt"], artifact_paths=["build/**"])
    worktree = object()
    monkeypatch.setattr(cli, "open_worktree", lambda *args: worktree)
    calls = []

    def fake_diff(wt: object, **kwargs: object) -> str:
        calls.append((wt, kwargs))
        return "diff contents"

    monkeypatch.setattr(cli, "diff", fake_diff)
    assert api.task_diff(config, store, record.id, stat=True) == "diff contents"
    assert calls == [(worktree, {"stat": True, "exclude": {"validation.txt"}, "artifact_paths": ["build/**"]})]


def test_agents_and_access_denied(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    record.update(pid=123)
    monkeypatch.setattr(api, "driver_alive", lambda record: True)

    class Process:
        pid = 123

        def __init__(self, pid: int) -> None:
            self.pid = pid

        def create_time(self) -> float:
            return 1000.0

        def cpu_percent(self, interval: float | None = None) -> float:
            assert interval is not None and interval > 0
            return 2.5

        def memory_info(self) -> SimpleNamespace:
            return SimpleNamespace(rss=2 * 1024 * 1024)

        def children(self, *, recursive: bool) -> list["Process"]:
            assert recursive
            return [Process(124)]

        def name(self) -> str:
            return "worker"

    monkeypatch.setattr(api.psutil, "Process", Process)
    agent = api.list_agents(config, store)[0]
    assert agent["rss_mb"] == 2 and agent["cpu_percent"] == 2.5
    assert agent["children"] == [{"pid": 124, "name": "worker", "rss_mb": 2}]
    assert agent["elapsed_s"] > 0 and datetime.fromisoformat(agent["started"])

    def denied(self: Process) -> float:
        raise psutil.AccessDenied(self.pid)

    monkeypatch.setattr(Process, "create_time", denied)
    assert api.list_agents(config, store)[0]["started"] is None


@pytest.mark.parametrize("worker,marked_from,expected", [
    ("codex", 4, [11, 11, 11]),
    ("codex", 1, [11, 22, 33]),
    ("codex", 3, [11, 11, 33]),
    ("other", 4, [11, 22, 33]),
])
def test_cached_turn_usage(tmp_path: Path, worker: str, marked_from: int, expected: list[int]) -> None:
    path = tmp_path / "events.jsonl"
    log = EventLog(path, "T1")
    with api._turn_lock:
        for n in range(1, 4):
            marker = {"usage": "turn"} if n >= marked_from else {}
            log.append("agent_turn", round=n, session="demo", worker=worker,
                       tokens_in=10 * n, tokens_cached_in=2 * n, tokens_out=3 * n, **marker)
            if n == 1:
                assert api._read_turns(path)[0]["tokens"] == 11
        incremental = api._read_turns(path)
        api._turn_cache.pop(path)
        assert api._read_turns(path) == incremental
        assert [turn["tokens"] for turn in incremental] == expected


def test_agent_turn_history(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    record.update(pid=123, round=25)
    monkeypatch.setattr(api, "driver_alive", lambda record: True)

    def denied(pid: int) -> None:
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(api.psutil, "Process", denied)
    path = record.events.path
    for round_number in range(1, 26):
        record.events.append("agent_turn", round=round_number, tokens_in=100 + round_number,
                             tokens_cached_in=40, tokens_out=5, duration_s=12, ok=True)
    with path.open("ab") as output:
        output.write(b'bad\n[]\n{"type":"build","round":25}\n')

    def turns() -> list[dict[str, Any]]:
        agent, = api.list_agents(config, store)
        return agent["turns"]

    assert turns() == [{"round": number, "tokens": 65 + number, "duration_s": 12.0, "ok": True}
                       for number in range(6, 26)]
    record.events.append("agent_turn", round=26, tokens_in="bad", tokens_cached_in=True, tokens_out=14, ok=False)
    assert turns()[-1] == {"round": 26, "tokens": 14, "duration_s": None, "ok": False}
    with path.open("ab") as output:
        output.write(b'{"type":"agent_turn","round":27}')
    assert turns()[-1]["round"] == 26
    with path.open("ab") as output:
        output.write(b"\n")
    assert [turn["round"] for turn in turns()] == list(range(8, 28))

    path.write_bytes(b'{"type":"agent_turn","round":1}\n')
    assert turns() == [{"round": 1, "tokens": 0, "duration_s": None, "ok": None}]
    replacement = path.with_suffix(".new")
    replacement.write_bytes(b'{"type":"agent_turn","round":2,"duration_s":3.5}\n')
    replacement.replace(path)
    assert turns() == [{"round": 2, "tokens": 0, "duration_s": 3.5, "ok": None}]

    original_open = Path.open

    def locked_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == path:
            raise PermissionError(self)
        return original_open(self, *args, **kwargs)

    with monkeypatch.context() as locked:
        locked.setattr(Path, "open", locked_open)
        agent, = api.list_agents(config, store)
        assert agent["turns"] == [] and agent["last_activity"] is None
        assert path not in api._turn_cache
    assert turns() == [{"round": 2, "tokens": 0, "duration_s": 3.5, "ok": None}]

    monkeypatch.setattr(api, "driver_alive", lambda record: False)
    assert api.list_agents(config, store) == [] and path not in api._turn_cache
    monkeypatch.setattr(api, "driver_alive", lambda record: True)
    path.unlink()
    assert turns() == []


def test_agents_live_worker_and_activity(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    config.profiles["default"] = Profile("default", "example-model", "high")
    driver = psutil.Process()
    script = (
        "import subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "try:\n"
        "    print(child.pid, flush=True)\n"
        "    sys.stdin.read()\n"
        "finally:\n"
        "    child.terminate()\n"
        "    child.wait()\n"
    )
    record.events.append("agent_event", round=3, kind="command", cmd="outside tail")
    with record.events.path.open("ab") as stream:
        stream.write(b" " * (8 * 1024 * 1024) + b"\n")
    record.events.append("agent_event", round=3, kind="command", cmd="earlier command")
    newest = record.events.append("agent_event", round=3, kind="command", cmd="latest\ncommand")
    record.events.append("agent_event", round=2, kind="command", cmd="different round")
    record.events.append("review", round=3, verdict="pass")
    path = record.events.path
    size = path.stat().st_size
    reads: list[tuple[int, int]] = []
    open_path = Path.open

    @contextmanager
    def track_read(stream: io.BufferedReader) -> Iterator[Mock]:
        with stream:
            def read(count: int) -> bytes:
                reads.append((stream.tell(), count))
                return stream.read(count)

            yield Mock(wraps=stream, read=Mock(side_effect=read))

    def open_log(self: Path, mode: str = "r", **kwargs: object) -> object:
        stream = open_path(self, mode, **kwargs)
        return track_read(stream) if self == path and mode == "rb" else stream

    monkeypatch.setattr(Path, "open", open_log)
    with subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        assert child.stdout is not None
        try:
            grandchild = int(child.stdout.readline())
            worker = psutil.Process(child.pid)
            tracked = {"pid": child.pid, "created": worker.create_time(), "role": "worker"}
            record.update(pid=driver.pid, pid_created=driver.create_time(),
                          foreground_command=command_digest(driver.cmdline()), round=3, state="coding",
                          session="session-id", validation_mode="agent+verify", tokens_billable=90,
                          budget_base=20, token_budget_per_task=80, children=[tracked])
            agent, = api.list_agents(config, store)
            assert (agent["project"], agent["title"], agent["profile"], agent["model"], agent["effort"]) == (
                "demo", "Example", "default", "example-model", "high")
            assert (agent["round"], agent["session"], agent["validation_mode"]) == (3, "session-id", "agent+verify")
            assert (agent["tokens_billable"], agent["tokens_cycle"], agent["budget"]) == (90, 70, 80)
            assert agent["last_activity"] == {"ts": newest["ts"], "type": "agent_event", "kind": "command",
                                              "summary": "$ latest command"}  # same form as the Log page
            assert reads == [(size - 65536, 65536)]
            running = agent["worker"]
            assert running["pid"] == child.pid and running["role"] == "worker"
            assert datetime.fromisoformat(running["started"]).timestamp() == pytest.approx(tracked["created"])
            assert running["elapsed_s"] >= 0 and running["cpu_percent"] >= 0 and running["rss_mb"] > 0
            tree = {node["pid"]: node for node in running["tree"]}
            node = tree[grandchild]
            assert node["ppid"] == psutil.Process(grandchild).ppid()
            assert node["ppid"] in tree.keys() | {child.pid} and node["name"] and node["rss_mb"] > 0
            record.update(profile="missing", children=[dict(tracked, created=tracked["created"] - 10)])
            record.events.append("check", name="build", round=3, ok=False, exit=1)
            stale, = api.list_agents(config, store)
            assert stale["worker"] is None and stale["model"] is None and stale["effort"] is None
            assert stale["last_activity"]["summary"] == "build failed"
        finally:
            child.communicate(timeout=10)


def test_slots(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    config.projects["demo"].max_parallel_tasks = 1
    config.projects["other"] = replace(config.projects["demo"], name="other", max_parallel_tasks=None)
    store = TaskStore(config.server.data_dir)
    for task_id, project, state in [("live-a", "demo", "coding"), ("live-b", "other", "queued"),
                                    ("wait-a", "demo", "queued"), ("wait-b", "other", "changes_requested"),
                                    ("dead", "demo", "coding"), ("draft", "other", "draft")]:
        store.create(TaskSpec(task_id, project, task_id, [], None, [], [], "Body", None), "default").update(state=state)
    monkeypatch.setattr(api, "driver_alive", lambda record: record.id.startswith("live"))
    assert api.slots(config, store) == {"global": {"limit": 2, "used": 2}, "quota": [], "projects": {
        "demo": {"limit": 1, "used": 1, "waiting": 1}, "other": {"limit": None, "used": 1, "waiting": 1}}}


def test_task_sessions(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    assert api.task_sessions(store, record.id) == []
    monkeypatch.setattr("orch.events.now_iso", lambda: "2026-11-24T00:00:00+00:00")
    first = record.events.append("agent_turn", round=1, session="first", profile="quick")
    record.events.append("agent_turn", round=2, session="first", profile="quick")
    record.events.append("state", round=2, reopened=True)
    monkeypatch.setattr("orch.events.now_iso", lambda: "2026-11-25T00:00:00+00:00")
    third = record.events.append("agent_turn", round=3, session="first", profile="deep")
    record.events.append("agent_turn", round=3, session="first", profile="deep")
    original = {"session": "first", "rounds": [1, 2, 3], "first_ts": first["ts"], "last_ts": third["ts"],
                "profiles": ["quick", "deep"], "restarted": False, "running": False, "path": None}
    assert api.task_sessions(store, record.id) == [original]
    record.events.append("state", round=3, restart=True)
    record.events.append("agent_turn", round=4, session=None, profile="quick")
    restarted = record.events.append("agent_turn", round=5, session="second", profile="quick")
    assert api.task_sessions(store, record.id) == [original, {
        "session": "second", "rounds": [5], "first_ts": restarted["ts"], "last_ts": restarted["ts"],
        "profiles": ["quick"], "restarted": True, "running": False, "path": None}]


def test_task_sessions_include_the_turn_still_running(config: Config) -> None:
    # Real run: the first turn's `agent_turn` event is written only when the turn ends, so the
    # Overview said "No sessions recorded" while the worker was mid-turn.
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    record.update(state=State.CODING.value, round=1, session="live-session", profile="default")
    assert api.task_sessions(store, record.id) == [{
        "session": "live-session", "rounds": [1], "first_ts": None, "last_ts": None,
        "profiles": ["default"], "restarted": False, "running": True, "path": None}]
    record.events.append("agent_turn", round=1, session="live-session", profile="default")
    record.update(state=State.AWAITING_REVIEW.value)
    assert [s["running"] for s in api.task_sessions(store, record.id)] == [False]


def rollout_file(home: Path, session: str, start: datetime) -> Path:
    directory = home / "sessions" / f"{start:%Y/%m/%d}"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"rollout-{start:%Y-%m-%dT%H-%M-%S}-{session}.jsonl"
    path.touch()
    return path


@pytest.mark.parametrize(("event_worker", "profile", "expected_worker"), [
    ("alternate", "default", "alternate"), (None, "quick", "alternate"), (None, "unknown", "codex"),
    ("claude", "default", None),
])
def test_task_sessions_rollout_path(config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                    event_worker: str | None, profile: str, expected_worker: str | None) -> None:
    for name in ("codex", "alternate"):
        config.workers[name] = CodexConfig(Path("codex"), [], name=name, home=tmp_path / name)
    config.workers["claude"] = ClaudeCodeConfig("claude", "claude", [], env={"CODEX_HOME": str(tmp_path / "codex")})
    config.profiles["default"] = Profile("default", "fake", "low")
    config.profiles["quick"] = Profile("quick", "fake", "low", worker="alternate")
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    start = datetime(2026, 12, 15, 10, 2, 11).astimezone()
    monkeypatch.setattr("orch.events.now_iso", lambda: "invalid timestamp")
    worker = {"worker": event_worker} if event_worker else {}
    record.events.append("agent_turn", round=1, session="session-id", profile=profile, **worker)
    monkeypatch.setattr("orch.events.now_iso", start.isoformat)
    record.events.append("agent_turn", round=2, session="session-id", profile="default")
    assert api.task_sessions(store, record.id, config)[0]["path"] is None
    paths = {name: rollout_file(tmp_path / name, "session-id", start) for name in ("codex", "alternate")}
    assert api.task_sessions(store, record.id, config)[0]["path"] == (str(paths[expected_worker]) if expected_worker else None)
    assert api.task_sessions(store, record.id, config=None)[0]["path"] is None


def test_task_sessions_running_rollout_path(config: Config, tmp_path: Path) -> None:
    config.workers["alternate"] = CodexConfig(Path("codex"), [], name="alternate", home=tmp_path)
    config.profiles["default"] = Profile("default", "fake", "low", worker="alternate")
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    record.update(state=State.CODING.value, session="live-session")
    path = rollout_file(tmp_path, "live-session", datetime.now())
    assert api.task_sessions(store, record.id, config)[0]["path"] == str(path)


def test_activity_summary_shows_the_command_not_its_powershell_launcher() -> None:
    event = {"type": "agent_event", "kind": "command",
             "cmd": r'"C:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -Command "rg -n \"x\" src"'}
    assert api._activity_summary(event) == '$ rg -n "x" src'


def test_agents_slots_and_sessions_routes(config: Config, tmp_path: Path) -> None:
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    record.transition(State.QUEUED)
    record.events.append("agent_turn", round=1, session="session-id", profile="default")
    config.profiles["default"] = Profile("default", "fake", "low")
    config.workers["codex"] = CodexConfig(Path("codex"), [], home=tmp_path)
    path = rollout_file(tmp_path, "session-id", datetime.now())
    sessions = api.task_sessions(store, record.id, config)
    assert sessions[0]["path"] == str(path)
    until = datetime.now().astimezone() + timedelta(hours=1)
    block_worker(config.server.data_dir, "codex", until, "rate limited", record.id)
    with server.make_server(config, host="127.0.0.1", port=0, schedule_interval=0) as httpd:
        thread = Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        conn = HTTPConnection("127.0.0.1", httpd.server_port, timeout=4)
        try:
            for prefix in ("/api/v1", "/api"):
                for route, expected in [("/agents", []), ("/autopilot", []), ("/slots", api.slots(config, store)),
                                        (f"/tasks/{record.id}/sessions", sessions)]:
                    conn.request("GET", prefix + route)
                    response = conn.getresponse()
                    assert response.status == 200 and json.loads(response.read()) == expected
            conn.request("GET", "/api/tasks")
            response = conn.getresponse()
            assert response.status == 200 and json.loads(response.read())[0]["quota_until"] == until.isoformat()
            conn.request("GET", "/api/v1/server")
            response = conn.getresponse()
            assert response.status == 200 and json.loads(response.read())["quota"] == api.quota_status(config)
            conn.request("GET", "/api/v1/tasks/missing/sessions")
            response = conn.getresponse()
            assert response.status == 404
            response.read()
        finally:
            conn.close()
            httpd.shutdown()
            thread.join()


def test_patch_stat_matches_git_style_and_ignores_signature() -> None:
    patch = ("From abc Mon Sep 17 00:00:00 2001\nSubject: [PATCH] x\n---\n"
             "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1,2 +1,2 @@\n-old\n+new\n+more\n"
             "diff --git a/b.txt b/b.txt\n--- a/b.txt\n+++ b/b.txt\n@@ -1 +0,0 @@\n-gone\n"
             "-- \n2.47.0\n")
    stat = api._patch_stat(patch)
    assert " src/a.py | 3 ++-" in stat and " b.txt    | 1 -" in stat
    assert stat.splitlines()[-1] == " 2 files changed, 2 insertions(+), 2 deletions(-)"


def test_stream_ignores_unpublished_events(config: Config) -> None:
    store = TaskStore(config.server.data_dir)
    record = create_task(store)
    for name in ("T-002", ".submit-demo"):
        directory = store.tasks_dir / name
        directory.mkdir()
        (directory / "events.jsonl").write_bytes(record.events.path.read_bytes())
        if name.startswith("."):
            (directory / "meta.json").touch()
    assert decode_token(EventStream(store.tasks_dir).token) == {record.id: 1}


def test_restart_projection_uses_current_settings(scenario: Scenario) -> None:
    config = scenario.env.config
    dead_run(scenario)
    with patch.object(autopilot, "read_state", return_value=SimpleNamespace(schedule_interval=5, pid=1)):
        for setting, expected in [(1, "pending"), (0, "disabled"), (1, "pending"),
                                  ("data_dir_changed", "data_dir_changed"), ("invalid_config", "invalid_config")]:
            change_restart_config(config, setting)
            run, = api.autopilot_runs(config)
            assert run["restart_status"] == expected


def test_autopilot_projection(config: Config) -> None:
    config.path.write_text("version: 1\nserver: {data_dir: data}\n"
                           "codex: {wrapper: demo}\n"
                           "profiles: {default: {model: demo, effort: low}}\n"
                           "projects: {demo: {repo: repo, base_branch: main, worktree_root: wt}}\n",
                           encoding="utf-8")
    directory = config.server.data_dir / "autopilot" / "demo" / "m1"
    directory.mkdir(parents=True)
    state = dict(project="demo", milestone="M1", status="running", pid=0, pid_created=None,
                 branch="dev/m1", current_task="A")
    (directory / "state.json").write_text(json.dumps(state), encoding="utf-8")
    events = EventLog(directory / "events.jsonl", "M1")
    for n in range(27):
        events.append("autopilot", step="waiting", index=n)
    run, = api.autopilot_runs(config)
    assert run == {**state, "dead": True, "restart_status": "invalid_state", "events": events.read()[-20:]}


@pytest.mark.parametrize("failure", ["plan", "registry"])
def test_autopilot_project_read_error(config: Config, failure: str) -> None:
    demo = config.project("demo")
    demo.plan_path.parent.mkdir(parents=True)
    demo.plan_path.write_text("project: demo\nmilestones: [{id: M1, title: Release}]\n", encoding="utf-8")
    healthy, = api.autopilot_runs(config, milestones=True)
    broken = replace(demo, name="broken")
    config.projects[broken.name] = broken
    if failure == "plan":
        broken.plan_path.write_text("project: [", encoding="utf-8")
        source = broken.plan_path
    else:
        broken.plan_path.write_text("project: broken\nmilestones: [{id: M2, title: Next}]\n", encoding="utf-8")
        source = config.server.data_dir / "integration" / "broken.json"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("{", encoding="utf-8")

    rows = api.autopilot_runs(config, milestones=True)
    assert [row for row in rows if row["project"] == "demo"] == [healthy]
    error_row, = (row for row in rows if row["status"] == "error")
    assert str(source) in error_row["error"]
    assert error_row == dict(project="broken", milestone="", status="error", error=error_row["error"], branch="",
                             budgets={}, usage={}, counters={}, events=[], plan_items=[], merged_count=0)
    if failure == "registry":
        planned, = (row for row in rows if row["project"] == "broken" and row["milestone"])
        assert (planned["milestone"], planned["status"], planned["title"]) == ("M2", "planned", "Next")
        assert planned["error"] == error_row["error"]
    else:
        assert rows == [healthy, error_row]

    directory = config.server.data_dir / "autopilot" / "broken" / "m2"
    directory.mkdir(parents=True)
    state = dict(project="broken", milestone="M2", status="stopped", branch="dev/m2",
                 counters={"tasks_merged": 1})
    (directory / "state.json").write_text(json.dumps(state), encoding="utf-8")
    rows = api.autopilot_runs(config, milestones=True)
    assert [row for row in rows if row["project"] == "demo"] == [healthy]
    run, = (row for row in rows if row["project"] == "broken")
    assert all(run[key] == value for key, value in state.items())
    assert run["merged_count"] == 1 and run["error"] == error_row["error"]
    assert api.autopilot_runs(config) == [{**state, "dead": False, "events": []}]


def test_milestone_acceptance_routes(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    project = config.project("demo")
    commit = "a" * 40
    entry = integration.IntegrationBranch("demo", "M1", "dev/m1", "main", "b" * 40,
                                          str(project.worktree_root), "2026-12-15T00:00:00+00:00", "cli")
    missing = replace(entry, milestone="deleted", branch="dev/deleted")
    with integration._registry(config, project) as (path, branches):
        branches.update({entry.branch: entry, missing.branch: missing})
        integration._save(path, branches)

    # Keep the registry, acceptance projection and HTTP handling real. Git history is covered in test_integration.
    def fake_git(args: list[str], cwd: Path, *, check: bool = True) -> str:
        assert cwd == project.repo
        if args[0] == "show-ref":
            return "" if args[-1] == f"refs/heads/{missing.branch}" else commit
        if args[0] == "log":
            return f"{commit}\trelease\n"
        assert args[0] == "diff"
        return ""

    monkeypatch.setattr(integration, "git", fake_git)
    monkeypatch.setattr(integration.ops, "_merge_readiness", lambda repo, base: (str(repo), base, None))
    store = TaskStore(config.server.data_dir)
    expected = integration.acceptance(config, store, "demo", entry.branch)
    assert expected["commits"] == [{"sha": commit, "subject": "release"}]
    with server.make_server(config, host="127.0.0.1", port=0, schedule_interval=0) as httpd:
        thread = Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        conn = HTTPConnection("127.0.0.1", httpd.server_port, timeout=4)
        try:
            for prefix in ("/api/", "/api/v1/"):
                for goal in ("demo/M1", "demo/m1", "demo/deleted", "unknown/M1"):
                    url = prefix + "autopilot/" + goal + "/acceptance"
                    conn.request("GET", url)
                    response = conn.getresponse()
                    payload = json.loads(response.read())
                    if goal == "demo/M1":
                        assert response.status == 200 and payload == expected
                    else:
                        assert response.status == 404
                for action in ("accept", "start", "resume"):
                    with pytest.raises(api.APIError) as exc:
                        server._write_route(prefix + "autopilot/demo/M1/" + action)
                    assert exc.value.status in {404, 405}

            plan_path = config.project("demo").plan_path
            plan_path.parent.mkdir(parents=True, exist_ok=True)
            plan_path.write_text("project: [", encoding="utf-8")
            conn.request("GET", "/api/autopilot?milestones=1")
            response = conn.getresponse()
            rows = json.loads(response.read())
            assert response.status == 200
            by_goal = {row["milestone"]: row for row in rows}
            assert by_goal["M1"]["registered"] and str(plan_path) in by_goal["M1"]["error"]
            assert by_goal[""]["status"] == "error"
            for goal in ("M1", "unregistered"):
                conn.request("GET", f"/api/autopilot/demo/{goal}/acceptance")
                response = conn.getresponse()
                payload = json.loads(response.read())
                assert response.status == 422 and str(plan_path) in payload["error"]
        finally:
            conn.close()
            httpd.shutdown()
            thread.join()
