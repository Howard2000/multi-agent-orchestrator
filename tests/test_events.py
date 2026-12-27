from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from enum import Enum
import json
from pathlib import Path

import pytest

from orch.events import EVENT_TYPES, EventLog, canonical_event, now_iso


def test_roundtrip(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "nested" / "events.jsonl", "T1")
    assert log.read() == []
    event = log.append("check", name="build", round=0, message="编译成功")
    assert event == {"ts": event["ts"], "task": "T1", "round": 0, "type": "check", "name": "build", "message": "编译成功"}
    assert log.read() == [event]
    assert "编译成功" in log.path.read_text(encoding="utf-8")
    assert "round" not in log.append("review", verdict="pass")
    assert log.read({"build"}) == [event]
    assert log.read(set()) == []
    assert log.tail(1) == log.read()[1:]
    assert log.tail(10) == log.read()
    assert log.tail(0) == []
    assert log.tail(-1) == []


def test_issue_close_event(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.jsonl", "A")
    event = log.append("issue", id="A#2", hash="abc", action="close", by="demo", reason="Fixed")
    assert event["task"] == "A" and log.read({"issue"}) == [event]


def test_timestamp() -> None:
    timestamp = now_iso()
    parsed = datetime.fromisoformat(timestamp)
    assert parsed.utcoffset() is not None
    assert parsed.microsecond == 0
    assert "." not in timestamp


def test_malformed_lines_and_bom(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_text('\ufeff{"type":"state"}\n\nnot json\n[]\nnull\n{"type":"test"}\n{"type":', encoding="utf-8")
    log = EventLog(path, "T1")
    assert log.read() == [{"type": "state"}, {"type": "check"}]
    assert log.read({"test"}) == [{"type": "check"}]


def test_mixed_check_events(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.jsonl", "T1")
    lines = ('{"type":"build","errors":[{"code":"C1"}],"error_count":1}\n'
             '{"type":"state","to":"testing"}\n'
             '{"type":"test","name":"unit","crashed":false,"log_path":"unit.log"}\n'
             '{"type":"check","name":"lint","ok":true}\n')
    log.path.write_text(lines, encoding="utf-8")
    build = {"type": "check", "name": "build", "issues": [{"code": "C1"}], "error_count": 1}
    unit = {"type": "check", "name": "unit", "crashed": False, "log_path": "unit.log"}
    lint = {"type": "check", "name": "lint", "ok": True}
    assert log.read() == [build, {"type": "state", "to": "testing"}, unit, lint]
    for name in ("build", "test", "check"):
        types = {name}
        assert log.read(types) == [build, unit, lint]
        assert types == {name}
    assert log.path.read_text(encoding="utf-8") == lines
    for line in lines.splitlines():
        event = json.loads(line)
        canonical_event(event)
        assert event == json.loads(line)


def test_mixed_worker_event_names(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.jsonl", "T1")
    log.path.write_text('{"type":"codex","round":1,"reason":"codex_failed"}\n'
                        '{"type":"codex_event","kind":"command"}\n'
                        '{"type":"agent_turn","round":2}\n'
                        '{"type":"agent_event","kind":"error"}\n', encoding="utf-8")
    first = {"type": "agent_turn", "round": 1, "reason": "codex_failed"}
    second = {"type": "agent_turn", "round": 2}
    assert log.read() == [first, {"type": "agent_event", "kind": "command"},
                          second, {"type": "agent_event", "kind": "error"}]
    assert log.read({"codex"}) == log.read({"agent_turn"}) == [first, second]
    assert log.read({"codex_event"}) == log.read({"agent_event"}) == log.read()[1::2]


def test_canonical_event_copies_only_to_rename() -> None:
    event = {"type": "codex_event", "paths": ["example.py"]}
    renamed = canonical_event(event)
    assert event["type"] == "codex_event"
    assert renamed == {**event, "type": "agent_event"}
    assert renamed["paths"] is event["paths"]
    for unchanged in (renamed, {}, {"type": "unknown"}, {"type": None}, {"type": []}):
        assert canonical_event(unchanged) is unchanged


def test_invalid_type_and_reserved_fields(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.jsonl", "T1")
    for name in ("unknown", "codex", "codex_event", "build", "test"):
        with pytest.raises(ValueError, match="type"):
            log.append(name)
    for field in ("ts", "task"):
        with pytest.raises(ValueError, match=field):
            log.append("state", **{field: "override"})
    # Python rejects duplicate explicitly bound type/round arguments itself.
    with pytest.raises(TypeError, match="type"):
        log.append("state", **{"type": "error"})
    with pytest.raises(TypeError, match="round"):
        log.append("state", 1, **{"round": 2})
    assert not log.path.exists()


def test_serialization(tmp_path: Path) -> None:
    class Verdict(Enum):
        PASS = "pass"

    log = EventLog(tmp_path / "events.jsonl", "T1")
    event = log.append("audit", path=tmp_path, nested={"verdict": Verdict.PASS})
    assert event["path"] == str(tmp_path)
    assert event["nested"] == {"verdict": "pass"}
    assert log.read() == [event]


def test_concurrent_append(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.jsonl", "T1")
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: log.append("agent_event", index=i), range(100)))
    lines = log.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 100
    assert {json.loads(line)["index"] for line in lines} == set(range(100))


@pytest.mark.parametrize("event_type", sorted(EVENT_TYPES))
def test_all_types(tmp_path: Path, event_type: str) -> None:
    log = EventLog(tmp_path / "events.jsonl", "T1")
    assert log.append(event_type)["type"] == event_type



@pytest.mark.slow
def test_multiprocess_append(tmp_path: Path) -> None:
    import subprocess
    import sys

    path = tmp_path / "events.jsonl"
    script = (
        "import sys; from pathlib import Path; from orch.events import EventLog; "
        "log = EventLog(Path(sys.argv[1]), 'T1'); worker = int(sys.argv[2]); "
        "[log.append('agent_event', worker=worker, index=i) for i in range(25)]"
    )
    procs = [subprocess.Popen([sys.executable, "-c", script, str(path), str(w)]) for w in range(4)]
    for proc in procs:
        assert proc.wait(timeout=30) == 0
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 100
    events = [json.loads(line) for line in lines]
    assert {(e["worker"], e["index"]) for e in events} == {(w, i) for w in range(4) for i in range(25)}



def test_append_lock_timeout_raises_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager
    from orch.locks import LockError

    @contextmanager
    def failing_lock(*args, **kwargs):
        raise LockError("timed out")
        yield

    monkeypatch.setattr("orch.events.file_write_lock", failing_lock)
    log = EventLog(tmp_path / "events.jsonl", "T1")
    with pytest.raises(OSError, match="timed out"):
        log.append("state", reason="test")
