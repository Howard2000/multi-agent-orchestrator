"""Reusable PID-file locks with stale-owner recovery and cancellable waits."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import sys
import threading
import time
from types import TracebackType
from typing import TypeVar
from urllib.parse import quote

import psutil


class LockError(Exception):
    """A lock file could not be accessed."""


_T = TypeVar("_T")


def _read_with_retry(read: Callable[[], _T], attempts: int, delay_s: float) -> _T:
    for _ in range(attempts - 1):
        try:
            return read()
        except PermissionError:
            time.sleep(delay_s)
    return read()


def read_text_with_retry(path: Path, *, encoding: str = "utf-8-sig",
                         attempts: int = 20, delay_s: float = 0.05) -> str:
    """Read text, retrying transient permission errors during atomic replacement."""
    return _read_with_retry(lambda: path.read_text(encoding=encoding), attempts, delay_s)


def read_bytes_with_retry(path: Path, *, attempts: int = 20, delay_s: float = 0.05) -> bytes:
    """Read bytes with the same retry behavior, preserving the file exactly."""
    return _read_with_retry(path.read_bytes, attempts, delay_s)


def test_lock_path(data_dir: Path, project: str) -> Path:
    """Use one safe filename per project, shared by drivers and doctor."""
    return data_dir / "locks" / f"{quote(project, safe='')}.tests.lock"


class FileLock:
    """Acquire a PID-file lock, recovering dead owners; inspect acquired on entry.

    A None timeout waits indefinitely unless abort is set. Context exit releases
    an acquired lock, including when the protected operation raises.
    """

    def __init__(self, path: Path, *, timeout: float | None, poll: float = 0.05,
                 abort: threading.Event | None = None) -> None:
        self.path = path
        self.poll = poll
        self.abort = abort
        self.timeout = timeout
        self.pid = os.getpid()
        self.acquired = False

    def _remove_stale(self) -> None:
        before = self.path.stat()
        try:
            owner = int(self.path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            raise
        except (OSError, ValueError, UnicodeError):
            stale = time.time() - before.st_mtime > 60
        else:
            stale = not psutil.pid_exists(owner)
        # Another contender may already have replaced the stale file.
        after = self.path.stat()
        if stale and (after.st_ino, after.st_mtime_ns, after.st_size) == (
                before.st_ino, before.st_mtime_ns, before.st_size):
            self.path.unlink()

    def __enter__(self) -> "FileLock":
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            while True:
                if self.abort is not None and self.abort.is_set():
                    return self
                try:
                    descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                        stream.write(str(self.pid))
                    self.acquired = True
                    return self
                except FileExistsError:
                    try:
                        self._remove_stale()
                    except (FileNotFoundError, PermissionError):
                        pass
                except PermissionError:
                    # Windows can deny access while another process deletes the file.
                    pass
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return self
                delay = self.poll if remaining is None else min(self.poll, remaining)
                if self.abort is not None:
                    self.abort.wait(delay)
                else:
                    time.sleep(delay)
        except OSError as exc:
            raise LockError(f"{self.path}: {exc}") from exc

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 traceback: TracebackType | None) -> None:
        if not self.acquired:
            return
        deadline = time.monotonic() + (5.0 if self.timeout is None else self.timeout)
        try:
            while True:
                try:
                    if self.path.read_text(encoding="utf-8-sig") == str(self.pid):
                        self.path.unlink()
                    return
                except (FileNotFoundError, UnicodeError):
                    return
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
        except OSError as error:
            raise LockError(f"{self.path}: {error}") from error
        finally:
            self.acquired = False



_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.Lock] = {}


def _thread_lock(path: Path) -> threading.Lock:
    resolved = path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[resolved] = lock
        return lock


@contextmanager
def file_write_lock(lock_path: Path, *, timeout: float = 10.0) -> Iterator[None]:
    """Serialize read-modify-write and append operations across threads and processes."""
    with _thread_lock(lock_path):
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open("a+b") as lock:
                if sys.platform == "win32":
                    import msvcrt

                    deadline = time.monotonic() + timeout
                    while True:
                        try:
                            lock.seek(0)
                            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                            break
                        except OSError as exc:
                            if time.monotonic() >= deadline:
                                raise LockError(f"{lock_path}: timed out waiting for file lock: {exc}") from exc
                            time.sleep(0.02)
                    try:
                        yield
                    finally:
                        try:
                            lock.seek(0)
                            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                        except OSError:
                            pass
                else:
                    import fcntl

                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        try:
                            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                        except OSError:
                            pass
        except LockError:
            raise
        except OSError as exc:
            raise LockError(f"{lock_path}: {exc}") from exc
