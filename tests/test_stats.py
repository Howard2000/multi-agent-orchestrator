from datetime import date
import json
from pathlib import Path

import pytest

from orch.stats import CheckStats, aggregate, collect, collect_checks, task_stats, totals
from orch.store import TaskRecord, TaskStore
from orch.taskspec import TaskSpec


def make_task(
    store: TaskStore, task_id: str, *, state: str = "queued", project: str = "demo",
    tags: list[str] | None = None,
) -> TaskRecord:
    record = store.create(
        TaskSpec(id=task_id, project=project, title=task_id, tags=tags or [], profile=None,
                 files_hint=[], acceptance=[], body="", source=None),
        "default",
    )
    record.update(state=state)
    return record


def test_check_stats(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    record = make_task(store, "T1")
    record.update(created="2026-11-02T10:00:00+08:00")
    record.events.append("check", name="unit", exit=0)
    record.events.append("check", name="unit", exit=1)
    record.events.append("check", name="unit", ok=False, exit=0, attempts=2)
    record.events.append("check", name="unit", ok=True, exit=0, flaky=True, attempts=2, source="integration")
    record.events.append("check", name="build", exit=0, timed_out=True)
    record.events.append("check", name="build", exit=0, aborted=True)
    record.events.append("check", name="build", exit=0, timed_out=True, ok=True)
    record.events.append("check", name="build", ok=True, exit=1, source="integration")
    with record.events.path.open("a", encoding="utf-8") as stream:
        stream.write('{"type":"test","name":"unit","exit":0}\n')
    older = make_task(store, "T2")
    older.update(created="2026-11-01T10:00:00+08:00")
    older.events.append("check", name="unit", ok=True, flaky=True)
    make_task(store, "T3", project="cpp-app").events.append("check", name="unit", ok=False)
    make_task(store, "T4", state="draft").events.append("check", name="unit", ok=True)
    assert collect_checks(store) == [
        CheckStats("cpp-app", "unit", 1, 1, 0),
        CheckStats("demo", "build", 4, 2, 0),
        CheckStats("demo", "unit", 6, 2, 2),
    ]
    assert collect_checks(store, project="demo", since=date(2026, 11, 2)) == [
        CheckStats("demo", "build", 4, 2, 0), CheckStats("demo", "unit", 5, 2, 1),
    ]
    assert task_stats(record).builds == 3


def test_task_stats(tmp_path: Path) -> None:
    record = make_task(TaskStore(tmp_path), "T1", state="merged", tags=["core"])
    record.update(tokens_billable=999)
    record.events.append("agent_turn", profile="default", tokens_in=100, tokens_cached_in=40,
                         tokens_out=20, duration_s=4.5)
    record.events.append("agent_turn", profile="default", tokens_in=50, tokens_cached_in=5, tokens_out=10, duration_s=8)
    record.events.append("check", name="build", exit=1)
    record.events.append("check", name="build", exit=0)
    record.events.append("review", verdict="changes_requested")
    record.events.append("review", verdict="pass")
    with record.events.path.open("a", encoding="utf-8") as stream:
        for target, timestamp in [
            ("awaiting_human", "2026-11-01T09:00:00+08:00"),
            ("queued", "2026-11-01T10:00:00+08:00"),
            ("building", "2026-11-01T10:00:10+08:00"),
            ("queued", "2026-11-01T10:02:00+08:00"),
            ("awaiting_human", "2026-11-01T02:04:05+00:00"),
            ("awaiting_human", "2026-11-01T10:05:00+08:00"),
            ("merged", "2026-11-02T10:00:00+08:00"),
        ]:
            stream.write(json.dumps({"type": "state", "to": target, "ts": timestamp}) + "\n")

    result = task_stats(record)
    assert (result.id, result.project, result.tags, result.state) == ("T1", "demo", ["core"], "merged")
    assert result.merged and not result.escalated
    assert result.profile == result.start_profile == "default"
    assert (result.tokens_in, result.tokens_out, result.tokens_billable) == (150, 30, 135)
    assert (result.codex_turns, result.worker_s) == (2, 12.5)
    assert (result.builds, result.failed_builds) == (2, 1)
    assert (result.reviews, result.rejections) == (2, 1)
    assert result.wall_s == 245


@pytest.mark.parametrize("worker,marked_from,expected", [
    ("codex", 4, (30, 9, 33)),  # Legacy totals
    ("codex", 1, (60, 18, 66)),
    ("codex", 3, (50, 15, 55)),
    ("other", 4, (60, 18, 66)),
])
def test_turn_usage(tmp_path: Path, worker: str, marked_from: int, expected: tuple[int, int, int]) -> None:
    record = make_task(TaskStore(tmp_path), "T1")
    record.update(tokens_billable=66)
    for n in range(1, 4):
        marker = {"usage": "turn"} if n >= marked_from else {}
        record.events.append("agent_turn", session="demo", worker=worker, tokens_in=10 * n,
                             tokens_cached_in=2 * n, tokens_out=3 * n, **marker)
    original = record.events.path.read_bytes()
    result = task_stats(record)
    assert (result.tokens_in, result.tokens_out, result.tokens_billable) == expected
    assert record.events.path.read_bytes() == original and record.meta["tokens_billable"] == 66


def test_legacy_sessions_and_counter_restart(tmp_path: Path) -> None:
    record = make_task(TaskStore(tmp_path), "T1")
    for session, inputs, cached in [
        ("demo", 20, 4), ("other", 30, 5), ("demo", 0, 0), ("demo", 40, 6),
        ("other", 35, 2), ("other", 40, 3),
    ]:
        record.events.append("agent_turn", session=session, tokens_in=inputs, tokens_cached_in=cached)
    # The interrupted turn has no total. A smaller cache count resets both counters.
    result = task_stats(record)
    assert result.tokens_in == 40 + 30 + 40
    assert result.tokens_billable == 34 + 25 + 37
    record.events.append("agent_turn", session="demo", tokens_in=0, tokens_cached_in=0, ok=True)
    record.events.append("agent_turn", session="demo", tokens_in=50, tokens_cached_in=10)
    assert task_stats(record).tokens_billable == result.tokens_billable + 40


def test_legacy_build_stats(tmp_path: Path) -> None:
    legacy = make_task(TaskStore(tmp_path / "old"), "T1")
    current = make_task(TaskStore(tmp_path / "new"), "T1")
    with legacy.events.path.open("a", encoding="utf-8") as stream:
        for fields in ({"exit": 1}, {"exit": 0, "timed_out": True}, {"exit": 0, "ok": False}):
            stream.write(json.dumps({"type": "build", **fields}) + "\n")
            current.events.append("check", name="build", **fields)
        stream.write('{"type":"test","name":"unit","exit":1}\n')
    current.events.append("check", name="unit", exit=1)
    old, new = task_stats(legacy), task_stats(current)
    assert (old.builds, old.failed_builds) == (new.builds, new.failed_builds) == (3, 2)


def test_legacy_worker_stats(tmp_path: Path) -> None:
    legacy = make_task(TaskStore(tmp_path / "old"), "T1")
    current = make_task(TaskStore(tmp_path / "new"), "T1")
    for record, turn_type, activity_type in ((legacy, "codex", "codex_event"),
                                             (current, "agent_turn", "agent_event")):
        record.events.path.write_text(
            json.dumps({"type": turn_type, "profile": "deep", "tokens_in": 11, "duration_s": 2}) + "\n"
            + json.dumps({"type": activity_type, "kind": "command"}) + "\n", encoding="utf-8",
        )
    result = task_stats(legacy)
    assert result == task_stats(current)
    assert (result.codex_turns, result.tokens_billable, result.worker_s) == (1, 11, 2)


def test_aggregate(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    merged = make_task(store, "T1", state="merged", tags=["ui", "core", "core"])
    merged.events.append("agent_turn", profile="default", tokens_in=100, duration_s=10)
    merged.events.append("review", verdict="changes_requested")
    merged.events.append("review", verdict="pass")
    merged.events.append("check", name="build", exit=0, timed_out=True)
    merged.update(profile="deep")
    failed = make_task(store, "T2", state="failed", tags=["core"])
    failed.update(profile="deep")
    failed.events.append("agent_turn", profile="deep", tokens_in=30, duration_s=90)
    failed.events.append("review", verdict="pass")
    abandoned = make_task(store, "T3", state="abandoned")
    abandoned.meta.pop("tags")

    tasks = [task_stats(record) for record in (merged, failed, abandoned)]
    assert tasks[0].escalated and tasks[0].start_profile == "default" and tasks[0].profile == "deep"
    assert tasks[2].start_profile == "default" and tasks[2].tags == []
    deep, default = aggregate(tasks, by=("profile",))
    assert default.key == {"profile": "default"}
    assert (default.tasks, default.merged, default.failed, default.abandoned) == (1, 0, 0, 1)
    assert default.reviewed_tasks == default.rejected_tasks == 0
    assert default.rejection_rate is None and default.rejections_per_review is None
    assert default.tokens_per_merged is None and default.wall_s_per_merged is None
    assert default.worker_s_per_merged is None and default.turns_per_merged is None
    assert default.failed_builds_per_merged is None
    assert deep.key == {"profile": "deep"}
    assert (deep.tasks, deep.merged, deep.failed, deep.abandoned) == (2, 1, 1, 0)
    assert (deep.reviewed_tasks, deep.rejected_tasks) == (2, 1)
    assert deep.rejection_rate == 0.5
    assert deep.rejections_per_review == pytest.approx(1 / 3)
    assert deep.tokens_per_merged == 100 and deep.wall_s_per_merged is None
    assert (deep.worker_s_per_merged, deep.turns_per_merged, deep.failed_builds_per_merged) == (10, 1, 1)
    assert (deep.escalated, deep.total_tokens) == (1, 130)

    assert [(group.key, group.tasks) for group in aggregate(tasks, by=("tag",))] == [
        ({"tag": "(none)"}, 1), ({"tag": "core"}, 2), ({"tag": "ui"}, 1),
    ]
    assert [(group.key, group.tasks) for group in aggregate(tasks, by=("profile", "tag"))] == [
        ({"profile": "deep", "tag": "core"}, 2),
        ({"profile": "deep", "tag": "ui"}, 1),
        ({"profile": "default", "tag": "(none)"}, 1),
    ]
    total = totals(tasks)
    assert total.key == {} and total.tasks == 3 and total.total_tokens == 130


def test_malformed_events(tmp_path: Path) -> None:
    record = make_task(TaskStore(tmp_path), "T1")
    record.events.append("agent_turn", tokens_in=25, tokens_out="bad", duration_s="bad")
    record.events.append("agent_turn", profile="deep", tokens_out=float("nan"), duration_s=float("inf"))
    with record.events.path.open("a", encoding="utf-8") as stream:
        stream.write('garbage\n{"type": "state", "to": "queued"}\n')
        stream.write('{"type": "state", "to": "queued", "ts": "bad"}\n')
    record.events.append("state", to="awaiting_human")

    result = task_stats(record)
    assert result.start_profile == "default"
    assert (result.codex_turns, result.tokens_billable, result.tokens_out, result.worker_s) == (2, 25, 0, 0)
    assert result.wall_s is None


def test_collect(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    for task_id, state, project, created in [
        ("old", "merged", "demo", "2026-11-01"),
        ("boundary", "merged", "demo", "2026-11-02"),
        ("other", "failed", "other", "2026-11-03"),
        ("draft", "draft", "demo", "2026-11-04"),
        ("unreadable", "queued", "demo", "2026-11-05"),
    ]:
        record = make_task(store, task_id, state=state, project=project)
        record.update(created=f"{created}T10:00:00+08:00")
        if task_id == "unreadable":
            record.events.path.unlink()
            record.events.path.mkdir()

    for task_id, contents in (("bad-json", "{"), ("bad-list", "[]")):
        directory = store.tasks_dir / task_id
        directory.mkdir()
        (directory / "meta.json").write_text(contents, encoding="utf-8")
    (store.tasks_dir / "bad-missing").mkdir()
    make_task(store, ".submit-demo")
    record = make_task(store, "bad-state")
    del record.meta["state"]
    (record.dir / "meta.json").write_text(json.dumps(record.meta), encoding="utf-8")
    make_task(store, "bad-date").update(created="not a date")

    skipped: list[str] = []
    assert [task.id for task in collect(store, skipped=skipped)] == ["old", "boundary", "other"]
    assert skipped == ["bad-date", "bad-json", "bad-list", "bad-state", "unreadable"]
    assert [task.id for task in collect(store)] == ["old", "boundary", "other"]
    skipped.clear()
    assert [task.id for task in collect(store, project="other", since=date(2026, 11, 3), skipped=skipped)] == ["other"]
    assert skipped == ["bad-date", "bad-json", "bad-list", "bad-state"]
    assert [task.id for task in collect(store, since=date(2026, 11, 2))] == ["boundary", "other"]
    assert [task.id for task in collect(store, project="demo", since=date(2026, 11, 2))] == ["boundary"]


def test_collect_orders_timestamps_and_filters_tags(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    make_task(store, "T1").update(created="2026-11-02T03:00:00", tags="core")
    make_task(store, "T2").update(created="2026-11-02T10:00:00+08:00", tags=["ui", {}, None])
    make_task(store, "T3").update(created="2026-11-02T02:00:00+00:00", tags=["core"])

    assert [(task.id, task.tags) for task in collect(store)] == [("T2", ["ui"]), ("T3", ["core"]), ("T1", [])]


@pytest.mark.parametrize("by", [(), ("state",), ("tag", "profile"), ("tag", "tag")])
def test_invalid_grouping(by: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="by"):
        aggregate([], by=by)
