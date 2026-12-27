"""A single, expiring local approval window per data directory."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import shlex
import sys
import threading
import time
from uuid import uuid4

from orch import confirm, terminal
from orch.config import Config
from orch.launch import console_python
from orch.locks import FileLock, LockError, read_text_with_retry
from orch.proc import process_created
from orch.server_state import live_process
from orch.store import _replace_with_retry


class RequestError(Exception):
    """The approval window could not be opened or monitored."""


class Expired(RequestError):
    """The caller no longer accepts a decision."""


_EXPIRED = "Approval request expired. You can still run the command yourself."
_REGISTRATION_SECONDS = 30
_CODES = {"approved": 0, "declined": 3, "failed": 2}


@contextmanager
def _exchange(directory: Path) -> Iterator[None]:
    # Hold only for short file transactions, never while prompting or applying.
    with FileLock(directory / "exchange.lock", timeout=5) as lock:
        if not lock.acquired:
            raise RequestError(f"{directory}: approval exchange is busy")
        yield


def _read(path: Path) -> dict:
    data = json.loads(read_text_with_retry(path))
    if not isinstance(data, dict):
        raise RequestError(f"{path}: invalid approval record")
    return data


def _write(path: Path, data: dict) -> None:
    temp = path.with_suffix(".tmp")
    try:
        temp.write_text(json.dumps(data), encoding="utf-8")
        _replace_with_retry(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _create(config: Config, command: list[str], timeout: float) -> Path:
    directory = config.server.data_dir.resolve() / "approvals"
    with _exchange(directory):
        for temp in directory.glob("*.tmp"):
            temp.unlink(missing_ok=True)
        for other in directory.glob("*.json"):
            try:
                old = _read(other)
                active = live_process(old["owner"], old["owner_created"])
            except (KeyError, TypeError, ValueError, RequestError):
                active = None  # Incomplete record from an interrupted requester.
            if active:
                raise RequestError(f"Approval request already open: {shlex.join(old['command'])}")
            other.unlink()
        path = directory / f"{uuid4().hex}.json"
        now = time.monotonic()
        _write(path, dict(config=str(config.path.resolve()), command=command, owner=os.getpid(),
                          owner_created=process_created(os.getpid()), deadline=now + timeout,
                          register_by=now + _REGISTRATION_SECONDS))
        return path


def _wait(path: Path) -> tuple[int, str]:
    while True:
        with _exchange(path.parent):
            data = _read(path)
            if result := data.get("result"):
                return _CODES[result], f"{result}: {data['message']}"
            now = time.monotonic()
            if not data.get("applying") and now >= data["deadline"]:
                return 5, _EXPIRED
            if "pid" in data:
                if not live_process(data["pid"], data["pid_created"]):
                    return 3, "declined: approval window closed"
            elif now >= data["register_by"]:
                return 2, "Approval window did not register within 30 seconds"
        time.sleep(0.1)


def request(config: Config, command: list[str], timeout: float) -> int:
    if not math.isfinite(timeout) or timeout < 0:
        raise RequestError("--timeout must be a finite, non-negative number of seconds")
    manual = shlex.join(["orch", "--config", str(config.path.resolve()), *command])
    if not terminal.has_desktop():
        raise RequestError(f"No desktop session. Ask the person to run: {manual}")
    path = _create(config, command, timeout)
    try:
        # wt treats semicolons as command separators even inside individual argv
        # entries. Pass only an opaque filename, never the project, id or options.
        child = [console_python(), "-m", "orch.cli", "_answer", os.fsencode(path).hex()]
        try:
            terminal.open_window(*terminal.window_command(child))
        except (OSError, ValueError) as exc:
            raise RequestError(f"Cannot open terminal: {exc}. Ask the person to run: {manual}") from exc
        code, message = _wait(path)
        print(message, file=sys.stderr if code else sys.stdout)
        return code
    finally:
        with _exchange(path.parent):
            path.unlink(missing_ok=True)


@dataclass
class Window:
    path: Path

    def _pending(self) -> dict:
        try:
            data = _read(self.path)
        except FileNotFoundError:
            raise Expired(_EXPIRED) from None
        if not live_process(data["owner"], data["owner_created"]) or time.monotonic() >= data["deadline"]:
            raise Expired(_EXPIRED)
        return data

    def check_pending(self) -> None:
        # A preview can take longer than the remaining time.
        self._pending()

    def begin(self) -> None:
        # Linearize acceptance with the waiter's timeout. Once answered in time,
        # wait for the actual outcome even if the operation itself takes longer.
        with _exchange(self.path.parent):
            data = self._pending()
            _write(self.path, dict(data, applying=True))

    def run(self, execute: Callable[[Path, list[str], "Window"], None]) -> int:
        with _exchange(self.path.parent):
            data = self._pending()
            if "pid" in data or time.monotonic() >= data["register_by"]:
                raise Expired(_EXPIRED)
            data.update(pid=os.getpid(), pid_created=process_created(os.getpid()))
            _write(self.path, data)

        def notify() -> None:
            with _exchange(self.path.parent):
                if not self.path.exists() or not _read(self.path).get("applying"):
                    print(f"\n{_EXPIRED} Press Enter to close.", flush=True)

        timer = threading.Timer(max(0, data["deadline"] - time.monotonic()), notify)
        timer.daemon = True
        timer.start()
        try:
            execute(Path(data["config"]), data["command"], self)
            result, message = "approved", "Operation completed"
        except (confirm.Declined, KeyboardInterrupt):
            result, message = "declined", "Confirmation declined"
        except Expired:
            raise
        except Exception as exc:
            result, message = "failed", str(exc)
        finally:
            timer.cancel()
        with _exchange(self.path.parent):
            if not self.path.exists():
                raise Expired(_EXPIRED)
            current = _read(self.path)
            if not current.get("applying") and time.monotonic() >= current["deadline"]:
                raise Expired(_EXPIRED)
            _write(self.path, dict(current, result=result, message=message))
        print(f"{result}: {message}")
        return _CODES[result]


def answer(token: str, execute: Callable[[Path, list[str], Window], None]) -> int:
    print("Requested by a program", flush=True)
    try:
        path = Path(os.fsdecode(bytes.fromhex(token)))
        if (not path.is_absolute() or path.parent.name != "approvals" or path.suffix != ".json"
                or len(path.stem) != 32 or not all(c in "0123456789abcdef" for c in path.stem)):
            raise RequestError("Invalid approval request path")
        return Window(path).run(execute)
    except Expired as exc:
        print(str(exc))
        return 5
    except (OSError, ValueError, LockError, RequestError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
