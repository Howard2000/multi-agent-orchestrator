"""Discovery and process identity for the per-data-directory server."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
from typing import TypeVar
from urllib.parse import urlsplit

import psutil

from orch.config import ServerConfig
from orch.locks import read_text_with_retry


class ServerError(Exception):
    """The server could not be started, inspected, or stopped."""


T = TypeVar("T")


def _access(operation: Callable[[], T]) -> T:
    # Windows can deny replace/unlink while a status reader still has the old file open.
    deadline = time.monotonic() + 1
    while True:
        try:
            return operation()
        except PermissionError:
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def live_process(pid: int, created: float) -> psutil.Process | None:
    try:
        process = psutil.Process(pid)
        if process.create_time() == created and process.status() != psutil.STATUS_ZOMBIE:
            return process
    except (OSError, psutil.Error):
        pass
    return None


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
    schedule_interval: float | None = None
    headless: bool = False

    def process(self) -> psutil.Process | None:
        return live_process(self.pid, self.pid_created)


def read_state(data_dir: Path, *, restart_defaults: ServerConfig | None = None) -> ServerState | None:
    """Use a legacy URL for connections, but config defaults for missing restart settings."""
    path = data_dir / "server.json"
    try:
        fields = json.loads(read_text_with_retry(path))
        if not isinstance(fields, dict):
            return None
        if "host" not in fields or "port" not in fields:
            endpoint = urlsplit(fields.get("url", ""))
            fields.setdefault("host", restart_defaults.host if restart_defaults else endpoint.hostname)
            fields.setdefault("port", restart_defaults.port if restart_defaults else endpoint.port)
        state = ServerState(**fields)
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
