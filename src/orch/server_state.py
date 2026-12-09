"""Discovery and process identity for the per-data-directory server."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
from typing import TypeVar

import psutil


class ServerError(Exception):
    """The server could not be started, inspected, or stopped."""


T = TypeVar("T")


def _access(operation: Callable[[], T]) -> T:
    # Windows can deny opens while a file is pending deletion, and deny
    # replace/unlink while a status reader still has the old file open.
    deadline = time.monotonic() + 1
    while True:
        try:
            return operation()
        except PermissionError:
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


@dataclass(frozen=True)
class ServerState:
    pid: int
    pid_created: float
    host: str
    port: int
    url: str
    token: str
    started: str
    version: str
    config: str
    schedule_interval: float

    def process(self) -> psutil.Process | None:
        try:
            process = psutil.Process(self.pid)
            if (math.isclose(process.create_time(), self.pid_created, rel_tol=0, abs_tol=1)
                    and process.status() != psutil.STATUS_ZOMBIE):
                return process
        except (OSError, psutil.Error):
            pass
        return None


def read_state(data_dir: Path) -> ServerState | None:
    path = data_dir / "server.json"
    try:
        contents = _access(lambda: path.read_text(encoding="utf-8-sig"))
        state = ServerState(**json.loads(contents))
        return state if state.process() is not None else None
    except (FileNotFoundError, ValueError, TypeError, OverflowError):
        return None


def write_state(data_dir: Path, state: ServerState) -> None:
    path = data_dir / "server.json"
    data_dir.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=data_dir, prefix=".server-",
                              delete=False)
    try:
        with temp:
            json.dump(asdict(state), temp)
        _access(lambda: os.replace(temp.name, path))
    finally:
        Path(temp.name).unlink(missing_ok=True)


def remove_state(data_dir: Path) -> None:
    """Remove discovery state while the lifetime lock is still held."""
    _access(lambda: (data_dir / "server.json").unlink(missing_ok=True))
