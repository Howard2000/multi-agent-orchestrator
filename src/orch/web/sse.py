"""Complete-line event cursors and resumable server-sent events."""

import base64
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import threading
import time
from typing import Any, Iterator

from orch.events import canonical_event
from orch.web.api import APIError, TASK_ID


def encode_token(lines: dict[str, int]) -> str:
    return base64.urlsafe_b64encode(json.dumps(lines, separators=(",", ":"), sort_keys=True).encode()).decode().rstrip("=")


def decode_token(token: str) -> dict[str, int]:
    try:
        data = json.loads(base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True))
        if not isinstance(data, dict) or any(
                TASK_ID.fullmatch(key) is None or type(value) is not int or value < 0
                for key, value in data.items()):
            raise ValueError("invalid cursor")
        return data
    except (ValueError, UnicodeError) as exc:
        raise APIError(400, "Invalid stream since token") from exc


@dataclass
class Cursor:
    line: int = 0
    offset: int = 0


class EventStream:
    def __init__(self, tasks_dir: Path, since: str | None = None) -> None:
        self.tasks_dir = tasks_dir
        self.cursors: dict[str, Cursor] = {}
        self.resume = decode_token(since) if since is not None else {}
        for path in self._paths():
            cursor = Cursor()
            target = self.resume.get(path.parent.name, 0) if since is not None else None
            with path.open("rb") as stream:
                while target is None or cursor.line < target:
                    line = stream.readline()
                    if not line.endswith(b"\n"):
                        break
                    cursor.line += 1
                    cursor.offset = stream.tell()
            self.cursors[path.parent.name] = cursor

    def _paths(self) -> list[Path]:
        return sorted(path for path in self.tasks_dir.glob("*/events.jsonl")
                      if TASK_ID.fullmatch(path.parent.name) and path.is_file() and path.with_name("meta.json").is_file())

    @property
    def token(self) -> str:
        return encode_token({**self.resume, **{task: cursor.line for task, cursor in self.cursors.items()}})

    def poll(self) -> Iterator[tuple[str, dict[str, Any]]]:
        for path in self._paths():
            task = path.parent.name
            cursor = self.cursors.setdefault(task, Cursor())
            try:
                with path.open("rb") as stream:
                    stream.seek(cursor.offset)
                    while True:
                        line = stream.readline()
                        if not line.endswith(b"\n"):
                            break
                        cursor.offset = stream.tell()
                        cursor.line += 1
                        try:
                            event = json.loads(line.decode("utf-8-sig", errors="replace"))
                        except ValueError:
                            continue
                        if isinstance(event, dict):
                            event = canonical_event(event)
                            yield self.token, {"task": task, "line": cursor.line, "event": event}
            except FileNotFoundError:
                continue


def write_stream(handler: BaseHTTPRequestHandler, stream: EventStream, stop: threading.Event,
                 ticks: Callable[[], dict[str, Any]] | None = None) -> None:
    def emit(kind: str, data: dict[str, Any], token: str | None = None) -> None:
        message = (f"id: {token}\n" if token is not None else "")
        message += f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        handler.wfile.write(message.encode("utf-8"))
        handler.wfile.flush()

    try:
        tick_count = ticks()["tick_count"] if ticks is not None else None
        emit("ready", {"token": stream.token}, stream.token)
        heartbeat = time.monotonic()
        while not stop.wait(0.5):
            for token, event in stream.poll():
                emit("task-event", event, token)
            if ticks is not None:
                stats = ticks()
                if stats["tick_count"] != tick_count:
                    tick_count = stats["tick_count"]
                    emit("tick", {key: stats.get(key) for key in (
                        "tick_count", "last_tick", "last_tick_duration_s", "last_tick_error", "schedule_interval",
                    )})
            if time.monotonic() - heartbeat >= 15:
                emit("heartbeat", {})
                heartbeat = time.monotonic()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
        pass
