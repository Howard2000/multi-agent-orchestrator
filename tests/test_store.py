from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from orch.locks import read_text_with_retry
from orch.states import InvalidTransition, State
from orch.store import StoreError, TaskStore
from orch.taskspec import TaskSpec, parse_task, parse_task_text


@pytest.fixture
def spec() -> TaskSpec:
    return parse_task_text('''---
id: T1
project: demo
title: 修复调度
tags: [bugfix]
profile: deep
files_hint: [src/main.py]
acceptance:
  - build: pass
  - 中文
---
## Background
Task body.
''')


def test_read_text_with_retry_recovers(tmp_path: Path) -> None:
    with patch.object(Path, "read_text", side_effect=[PermissionError(), PermissionError(), "ready"]) as read:
        assert read_text_with_retry(tmp_path / "meta.json", delay_s=0.001) == "ready"
    assert read.call_count == 3


def test_read_text_with_retry_raises_last_error(tmp_path: Path) -> None:
    last = PermissionError("last attempt")
    with patch.object(Path, "read_text", side_effect=[PermissionError(), PermissionError(), last]) as read:
        with pytest.raises(PermissionError) as exc:
            read_text_with_retry(tmp_path / "meta.json", attempts=3, delay_s=0.001)
    assert exc.value is last
    assert read.call_count == 3


def test_read_text_with_retry_propagates_missing_file(tmp_path: Path) -> None:
    missing = FileNotFoundError("missing")
    with patch.object(Path, "read_text", side_effect=missing) as read:
        with pytest.raises(FileNotFoundError) as exc:
            read_text_with_retry(tmp_path / "meta.json", delay_s=0.001)
    assert exc.value is missing
    assert read.call_count == 1


def test_create_load(tmp_path: Path, spec: TaskSpec) -> None:
    store = TaskStore(tmp_path)
    assert not store.exists(spec.id)
    record = store.create(spec, "quick")
    assert store.exists(spec.id)
    assert record.dir == tmp_path / "tasks" / "T1"
    assert record.id == spec.id
    assert record.state is State.DRAFT
    assert record.round == 0
    assert record.meta == {
        "id": "T1", "project": "demo", "title": "修复调度", "tags": ["bugfix"],
        "profile": "quick", "state": "draft", "round": 0,
        "created": record.meta["created"], "updated": record.meta["created"],
        "session": None, "branch": None, "worktree": None,
    }
    loaded = store.load("T1")
    assert loaded.meta == record.meta
    assert replace(loaded.spec(), source=None) == spec
    event = loaded.events.read()[0]
    assert event["type"] == "state" and event["from"] is None and event["to"] == "draft"
    text = (record.dir / "meta.json").read_text(encoding="utf-8")
    assert '  "title": "修复调度"' in text
    assert not (record.dir / "meta.json.tmp").exists()


def test_load_retries_permission_errors(tmp_path: Path, spec: TaskSpec) -> None:
    store = TaskStore(tmp_path)
    record = store.create(spec, "deep")
    with patch.object(Path, "read_text", side_effect=[PermissionError(), PermissionError(), json.dumps(record.meta)]):
        assert store.load("T1").meta == record.meta


def test_load_raises_store_error_after_retries(tmp_path: Path, spec: TaskSpec) -> None:
    store = TaskStore(tmp_path)
    store.create(spec, "deep")
    denied = PermissionError("sharing violation")
    with patch.object(Path, "read_text", side_effect=denied) as read, patch("orch.locks.time.sleep"):
        with pytest.raises(StoreError, match="meta.json") as exc:
            store.load("T1")
    assert exc.value.__cause__ is denied
    assert read.call_count == 20


def test_update_retries_permission_errors(tmp_path: Path, spec: TaskSpec) -> None:
    store = TaskStore(tmp_path)
    record = store.create(spec, "deep")
    store.load("T1").update(session="session-id")
    latest = (record.dir / "meta.json").read_text(encoding="utf-8")
    with patch.object(Path, "read_text", side_effect=[PermissionError(), latest]):
        record.update(round=2)
    assert store.load("T1").meta == record.meta
    assert record.meta["session"] == "session-id"
    assert record.round == 2


def test_source_text_preserved(tmp_path: Path, spec: TaskSpec) -> None:
    path = tmp_path / "source.md"
    text = '\ufeff---\nid: T1\nproject: demo\ntitle: 示例\nextra: preserve me\n---\n\nBody\n\n'
    path.write_text(text, encoding="utf-8")
    record = TaskStore(tmp_path).create(parse_task(path), "deep")
    assert (record.dir / "task.md").read_text(encoding="utf-8") == text
    assert record.spec().title == "示例"


def test_duplicate_and_missing(tmp_path: Path, spec: TaskSpec) -> None:
    store = TaskStore(tmp_path)
    record = store.create(spec, "deep")
    before = (record.dir / "meta.json").read_bytes()
    with pytest.raises(StoreError, match="T1"):
        store.create(spec, "quick")
    assert (record.dir / "meta.json").read_bytes() == before
    with pytest.raises(StoreError, match="missing"):
        store.load("missing")


def test_transition_and_update(tmp_path: Path, spec: TaskSpec, monkeypatch: pytest.MonkeyPatch) -> None:
    store = TaskStore(tmp_path)
    record = store.create(spec, "deep")
    monkeypatch.setattr("orch.store.now_iso", lambda: "2026-11-07T01:02:03+08:00")
    record.update(round=2, session="session-id")
    record.transition(State.QUEUED, reason="开始")
    loaded = store.load("T1")
    assert loaded.state is State.QUEUED
    assert loaded.round == 2
    assert loaded.meta["session"] == "session-id"
    assert loaded.meta["updated"] == "2026-11-07T01:02:03+08:00"
    event = loaded.events.tail(1)[0]
    assert {key: event[key] for key in ("from", "to", "round", "reason")} == {
        "from": "draft", "to": "queued", "round": 2, "reason": "开始",
    }


def test_invalid_transition_writes_nothing(tmp_path: Path, spec: TaskSpec) -> None:
    record = TaskStore(tmp_path).create(spec, "deep")
    meta = record.meta.copy()
    before = {path: path.read_bytes() for path in record.dir.iterdir()}
    with pytest.raises(InvalidTransition):
        record.transition(State.CODING)
    assert record.meta == meta
    assert {path: path.read_bytes() for path in record.dir.iterdir()} == before


def test_list_skips_unpublished_but_reports_damaged_metadata(tmp_path: Path, spec: TaskSpec) -> None:
    store = TaskStore(tmp_path)
    store.create(spec, "quick")
    staging = store.tasks_dir / ".submit-demo"
    staging.mkdir()
    (staging / "meta.json").write_text("{", encoding="utf-8")
    orphan = store.tasks_dir / "T2"
    orphan.mkdir()
    (orphan / "events.jsonl").touch()
    assert [task.id for task in store.list()] == ["T1"]
    (orphan / "meta.json").write_text("{", encoding="utf-8")
    with pytest.raises(StoreError, match="T2.*meta.json"):
        store.list()


def test_list_order(tmp_path: Path, spec: TaskSpec) -> None:
    store = TaskStore(tmp_path)
    assert store.list() == []
    later = store.create(spec, "deep")
    earlier = store.create(replace(spec, id="T2"), "quick")
    later.update(created="2026-11-06T10:00:00+00:00")
    earlier.update(created="2026-11-06T12:00:00+08:00")
    assert [record.id for record in store.list()] == ["T2", "T1"]


def test_round_path(tmp_path: Path, spec: TaskSpec) -> None:
    record = TaskStore(tmp_path).create(spec, "deep")
    path = record.round_path(3, "result.md")
    assert path == record.dir / "rounds" / "r3.result.md"
    assert path.parent.is_dir()
    assert record.round_path(3, "result.md") == path


def test_metadata_bom(tmp_path: Path, spec: TaskSpec) -> None:
    store = TaskStore(tmp_path)
    record = store.create(spec, "deep")
    (record.dir / "meta.json").write_text("\ufeff" + json.dumps(record.meta), encoding="utf-8")
    assert store.load("T1").meta == record.meta



@pytest.mark.slow
def test_multiprocess_update(tmp_path: Path, spec: TaskSpec) -> None:
    import subprocess
    import sys

    store = TaskStore(tmp_path)
    record = store.create(spec, "deep")
    reader_ready = tmp_path / "reader-ready"
    writers_done = tmp_path / "writers-done"
    setup = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from orch.store import TaskStore\n"
        "store = TaskStore(Path(sys.argv[1]))\n"
        "ready = Path(sys.argv[2])\n"
    )
    reader_script = setup + (
        "done = Path(sys.argv[3])\n"
        "store.load('T1')\n"
        "ready.touch()\n"
        "while not done.exists():\n"
        "    store.load('T1')\n"
    )
    writer_script = setup + (
        "worker = int(sys.argv[3])\n"
        "while not ready.exists():\n"
        "    time.sleep(0.01)\n"
        "for i in range(20):\n"
        "    store.load('T1').update(round=i, last_worker=worker)\n"
    )
    reader = subprocess.Popen([
        sys.executable, "-c", reader_script, str(tmp_path), str(reader_ready), str(writers_done),
    ])
    writers = []
    try:
        for worker in range(4):
            writers.append(subprocess.Popen([
                sys.executable, "-c", writer_script, str(tmp_path), str(reader_ready), str(worker),
            ]))
        writer_codes = [writer.wait(timeout=30) for writer in writers]
        writers_done.touch()
        assert [reader.wait(timeout=30), *writer_codes] == [0] * (len(writers) + 1)
    finally:
        for proc in [reader, *writers]:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    loaded = store.load("T1")
    assert loaded.meta["round"] == 19
    assert not list(record.dir.glob("*.tmp"))



def test_unserializable_update_raises_store_error(tmp_path: Path, spec: TaskSpec) -> None:
    store = TaskStore(tmp_path)
    record = store.create(spec, "deep")
    before_meta = record.meta.copy()
    before_bytes = (record.dir / "meta.json").read_bytes()
    for bad in (Path("not-serializable"), {1, 2}):
        with pytest.raises(StoreError, match="meta.json"):
            record.update(bad=bad)
        assert record.meta == before_meta
        assert (record.dir / "meta.json").read_bytes() == before_bytes


@pytest.mark.slow
def test_multiprocess_update_preserves_disjoint_fields(tmp_path: Path, spec: TaskSpec) -> None:
    import subprocess
    import sys

    store = TaskStore(tmp_path)
    store.create(spec, "deep")
    ready = tmp_path / "go"
    script = (
        "import sys, time; from pathlib import Path; from orch.store import TaskStore; "
        "store = TaskStore(Path(sys.argv[1])); worker = int(sys.argv[2]); ready = Path(sys.argv[3]); "
        "rec = store.load('T1'); "
        "\nwhile not ready.exists(): time.sleep(0.01)\n"
        "[rec.update(**{f'w{worker}': i}) for i in range(15)]"
    )
    procs = [subprocess.Popen([sys.executable, "-c", script, str(tmp_path), str(w), str(ready)]) for w in range(4)]
    ready.write_text("1", encoding="utf-8")
    for proc in procs:
        assert proc.wait(timeout=30) == 0
    loaded = store.load("T1")
    for w in range(4):
        assert loaded.meta[f"w{w}"] == 14


def test_transition_publishes_metadata_before_event(tmp_path: Path, spec: TaskSpec) -> None:
    store = TaskStore(tmp_path)
    record = store.create(spec, "deep")
    record.update(state="awaiting_review", review_rounds=0)
    with patch.object(record.events, "append", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        record.transition(State.CHANGES_REQUESTED, meta_updates={"review_rounds": 1, "review_pending": True})
    saved = store.load(record.id)
    assert saved.state == State.CHANGES_REQUESTED
    assert saved.meta["review_rounds"] == 1 and saved.meta["review_pending"]
