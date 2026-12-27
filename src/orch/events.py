"""Thread-safe, append-only JSON event logs."""

from datetime import datetime
from enum import Enum
import json
from pathlib import Path
import threading
from typing import Any

from orch.locks import LockError, file_write_lock


EVENT_TYPES = frozenset({
    "state", "agent_turn", "agent_event", "prepare", "check", "audit", "review", "human",
    "merge", "error", "handoff", "lock", "recovery", "quota", "pack", "planner", "autopilot", "issue",
})
_LEGACY_TYPES = {"codex": "agent_turn", "codex_event": "agent_event", "build": "check", "test": "check"}


def canonical_types(types: set[str]) -> set[str]:
    """Accept legacy type names in read filters."""
    return {_LEGACY_TYPES.get(name, name) for name in types}


def canonical_event(event: dict) -> dict:
    """Return a shallow copy only when the logged event type needs renaming."""
    name = event.get("type")
    if not isinstance(name, str) or name not in _LEGACY_TYPES:
        return event
    mapped = {**event, "type": _LEGACY_TYPES[name]}
    if name == "build":
        mapped["name"] = "build"
        if "errors" in mapped:
            mapped["issues"] = mapped.pop("errors")
    return mapped


def usage_delta(total: dict[str, int], previous: dict[str, int]) -> dict[str, int]:
    """A decrease in any counter means the whole set of counters restarted."""
    if any(value < previous.get(key, 0) for key, value in total.items()):
        return total
    return {key: value - previous.get(key, 0) for key, value in total.items()}


class TurnUsage:
    """Convert legacy Codex totals in event order, keeping one baseline per session."""

    def __init__(self) -> None:
        self._totals: dict[str, dict[str, int]] = {}

    def normalize(self, event: dict) -> dict:
        session = event.get("session")
        if (event.get("usage") == "turn" or event.get("worker", "codex") != "codex"
                or not isinstance(session, str) or not session):
            return event
        total = {}
        for key in ("tokens_in", "tokens_cached_in", "tokens_out", "tokens_reasoning_out"):
            value = event.get(key)
            total[key] = value if type(value) is int and value >= 0 else 0
        previous = self._totals.get(session, {})
        # Interrupted turns without a completion recorded zeroes, not a new baseline.
        if any(total.values()) or event.get("ok") is True:
            self._totals[session] = total
        return {**event, **usage_delta(total, previous)}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _json_default(value: Any) -> Any:
    return value.value if isinstance(value, Enum) else str(value)


class EventLog:
    def __init__(self, path: Path, task_id: str) -> None:
        self.path = path
        self.task_id = task_id
        self._lock = threading.Lock()

    def append(self, type: str, round: int | None = None, **fields: Any) -> dict:
        if type not in EVENT_TYPES:
            raise ValueError(f"{self.path}: invalid event type {type!r}")
        reserved = fields.keys() & {"ts", "task", "type", "round"}
        if reserved:
            raise ValueError(f"{self.path}: reserved event fields: {', '.join(sorted(reserved))}")
        with self._lock:
            event = {"ts": now_iso(), "task": self.task_id, "type": type, **fields}
            if round is not None:
                event["round"] = round
            line = json.dumps(event, ensure_ascii=False, default=_json_default)
            try:
                with file_write_lock(self.path.with_suffix(".lock")):
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with self.path.open("a", encoding="utf-8") as stream:
                        stream.write(line + "\n")
                        stream.flush()
            except LockError as exc:
                raise OSError(str(exc)) from exc
        return json.loads(line)

    def read(self, types: set[str] | None = None) -> list[dict]:
        if types is not None:
            types = canonical_types(types)
        events = []
        with self._lock:
            try:
                stream = self.path.open(encoding="utf-8-sig", errors="replace")
            except FileNotFoundError:
                return []
            with stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    event = canonical_event(event)
                    name = event.get("type")
                    if types is None or (isinstance(name, str) and name in types):
                        events.append(event)
        return events

    def tail(self, n: int) -> list[dict]:
        return self.read()[-n:] if n > 0 else []
