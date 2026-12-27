"""Stream subprocess output and stop complete process trees."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import io
import math
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Any

import psutil

from orch import programs


class ProcError(Exception):
    """An error occurred while starting, stopping or streaming a process."""


@dataclass
class ProcResult:
    exit_code: int | None
    timed_out: bool
    aborted: bool
    duration_s: float
    pipe_left_open: bool = False


def command_digest(command: list[str]) -> str:
    """Identify a foreground driver without persisting its command-line arguments."""
    return hashlib.sha256(b"\0".join(os.fsencode(arg) for arg in command)).hexdigest()


def process_created(pid: int) -> float | None:
    try:
        return psutil.Process(pid).create_time()
    except (psutil.Error, OSError):
        return None


def _kill_tree(pid: int, *, created: float | None, ensure_stopped: bool) -> list[psutil.Process]:
    """Attempt each kill and retain the original process objects for the wait."""
    try:
        process = psutil.Process(pid)
        if created is not None:
            try:
                tolerance = 0 if ensure_stopped else 1
                if not math.isclose(process.create_time(), created, rel_tol=0, abs_tol=tolerance):
                    return []
            except psutil.AccessDenied:
                if ensure_stopped:
                    raise
                return []
        descendants = process.children(recursive=True)
    except psutil.NoSuchProcess:
        return []
    for target in [*reversed(descendants), process]:
        try:
            target.kill()
        except psutil.NoSuchProcess:
            pass
        except (psutil.Error, OSError):
            if not ensure_stopped:
                raise
    return [*descendants, process]


def kill_tree(pid: int, *, created: float | None = None) -> bool:
    """Report a kill only if we found the matching tree and it stopped."""
    tree = _kill_tree(pid, created=created, ensure_stopped=False)
    if not tree:
        return False
    _, alive = psutil.wait_procs(tree, timeout=1)
    return not alive


def _poll_tree(tree: list[psutil.Process], deadline: float) -> list[int]:
    """Finish an interrupted group wait without letting one failed wait block the others."""
    while tree:
        alive = []
        for target in tree:
            try:
                target.wait(timeout=0)  # Reap our own children on POSIX.
            except psutil.NoSuchProcess:
                continue
            except (psutil.Error, OSError):
                pass
            if target.is_running():
                alive.append(target)
        tree = alive
        remaining = deadline - time.monotonic()
        if not tree or remaining <= 0:
            break
        time.sleep(min(0.05, remaining))
    return [target.pid for target in tree]


def stop_tree(pid: int, *, created: float | None) -> None:
    """Ensure a recorded process tree is gone, even if it exited on its own."""
    try:
        process = psutil.Process(pid)
        if created is None:
            if process.is_running():
                raise ProcError(f"Cannot identify process {pid}")
            return
        if process.create_time() != created:
            return
    except psutil.NoSuchProcess:
        return
    tree = _kill_tree(pid, created=created, ensure_stopped=True)
    if not tree:
        return
    deadline = time.monotonic() + 5
    try:
        _, alive = psutil.wait_procs(tree, timeout=5)
    except (psutil.Error, OSError) as exc:
        if isinstance(exc, psutil.NoSuchProcess):
            tree = [target for target in tree if target.pid != exc.pid]
        survivors = _poll_tree(tree, deadline)
    else:
        survivors = [target.pid for target in alive if target.is_running()]
    if survivors:
        raise ProcError(f"Still running after cleanup: {', '.join(map(str, sorted(survivors)))}")


def run_streaming(
    args: list[str], *, cwd: Path, stdin_text: str | queue.SimpleQueue[str | None] | None,
    encoding: str = "utf-8", timeout_s: float | None,
    on_stdout_line: Callable[[str], Any] | None = None,
    stderr_path: Path | None = None, abort: threading.Event | None = None,
    env: dict | None = None,
    on_spawn: Callable[[int], None] | None = None,
) -> ProcResult:
    """Deliver decoded stdout lines (including newlines); send stdin as UTF-8.

    For interactive programs, enqueue text as replies arrive and None to close stdin.
    Both pipes run in threads so a child that stops reading stdin cannot block
    timeout/abort handling. Callbacks run on the calling thread. Callback failures
    stop the child and raise ProcError.
    Descendants are remembered while polling and killed on exit. Stream cleanup
    waits at most five seconds; a remaining reader sets pipe_left_open.
    """
    started = time.monotonic()
    failures: queue.SimpleQueue[Exception] = queue.SimpleQueue()
    failed = threading.Event()
    output: queue.Queue[str] = queue.Queue(maxsize=256)
    output_ready = threading.Event()
    stop_reading = threading.Event()
    timed_out = aborted = False
    try:
        with ExitStack() as stack:
            stderr = (stack.enter_context(stderr_path.open("wb"))
                      if stderr_path is not None else subprocess.DEVNULL)
            process = subprocess.Popen(
                [programs.require(args[0], env), *args[1:]],
                cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=stderr, env=env,
            )
            assert process.stdin is not None and process.stdout is not None
            proc_stdin, proc_stdout = process.stdin, process.stdout
            descendants: dict[int, psutil.Process] = {}
            parent_created = process_created(process.pid)

            def remember_descendants() -> None:
                try:
                    for child in psutil.Process(process.pid).children(recursive=True):
                        # Retain Process objects as well as PIDs so kill() checks
                        # process identity instead of killing a reused PID.
                        descendants[child.pid] = child
                except (psutil.Error, OSError):
                    pass

            def remember_windows_orphans() -> None:
                # Windows retains the creator PID after its process exits.
                # Recover children spawned between the last poll and exit;
                # children() itself requires a live parent on this platform.
                if os.name != "nt" or parent_created is None:
                    return
                parents = {process.pid: parent_created}
                for child in descendants.values():
                    try:
                        parents[child.pid] = child.create_time()
                    except (psutil.Error, OSError):
                        pass
                try:
                    # A Windows ppid() query snapshots the process table. Only
                    # query processes young enough to be descendants of this launch.
                    candidates = []
                    for child in psutil.process_iter(["create_time"]):
                        created = child.info["create_time"]
                        if created is not None and created >= parent_created:
                            try:
                                candidates.append((child, child.ppid(), created))
                            except (psutil.Error, OSError):
                                continue
                except (psutil.Error, OSError):
                    return
                while True:
                    found = False
                    for child, parent, created in candidates:
                        if child.pid in parents or parent not in parents:
                            continue
                        if created >= parents[parent]:
                            descendants[child.pid] = child
                            parents[child.pid] = created
                            found = True
                    if not found:
                        break

            def read_stdout() -> None:
                try:
                    with io.TextIOWrapper(proc_stdout, encoding=encoding,
                                          errors="replace", newline="") as stream:
                        for line in stream:
                            if stop_reading.is_set():
                                break
                            if on_stdout_line is not None:
                                while not stop_reading.is_set():
                                    try:
                                        output.put(line, timeout=0.2)
                                        output_ready.set()
                                        break
                                    except queue.Full:
                                        continue
                except Exception as exc:
                    failures.put(exc)
                    failed.set()
                finally:
                    output_ready.set()

            def deliver_output() -> None:
                # Snapshot the batch so continuous output cannot starve timeout checks.
                if on_stdout_line is not None:
                    for _ in range(output.qsize()):
                        line = output.get_nowait()
                        if not failed.is_set():
                            try:
                                on_stdout_line(line)
                            except Exception as exc:
                                failures.put(exc)
                                failed.set()
                                stop_reading.set()
                                break

            def write_stdin() -> None:
                try:
                    with proc_stdin as stream:
                        if isinstance(stdin_text, queue.SimpleQueue):
                            while (chunk := stdin_text.get()) is not None:
                                stream.write(chunk.encode("utf-8"))
                                stream.flush()
                        elif stdin_text is not None:
                            stream.write(stdin_text.encode("utf-8"))
                except BrokenPipeError:
                    pass  # The child may exit without consuming the prompt.
                except Exception as exc:
                    failures.put(exc)
                    failed.set()

            reader = threading.Thread(target=read_stdout, name="proc-stdout", daemon=True)
            writer = threading.Thread(target=write_stdin, name="proc-stdin", daemon=True)
            try:
                if on_spawn is not None:
                    on_spawn(process.pid)
                reader.start()
                writer.start()
                next_scan = 0.0
                while True:
                    output_ready.clear()
                    deliver_output()
                    if time.monotonic() >= next_scan:
                        remember_descendants()
                        next_scan = time.monotonic() + 0.2
                    if process.poll() is not None:
                        break
                    if abort is not None and abort.is_set():
                        aborted = True
                        break
                    if timeout_s is not None and time.monotonic() - started >= timeout_s:
                        timed_out = True
                        break
                    if failed.is_set():
                        break
                    output_ready.wait(0.2)
            finally:
                if isinstance(stdin_text, queue.SimpleQueue):
                    stdin_text.put(None)
                remember_descendants()
                if process.poll() is None:
                    kill_tree(process.pid)
                process.wait()
                if reader.ident is not None:
                    reader.join(timeout=0.05)
                if reader.is_alive() or writer.is_alive():
                    remember_windows_orphans()
                for child in reversed(list(descendants.values())):
                    try:
                        child.kill()
                    except (psutil.Error, OSError):
                        pass
                join_deadline = time.monotonic() + 5
                while reader.is_alive() and time.monotonic() < join_deadline:
                    output_ready.clear()
                    deliver_output()
                    if reader.is_alive():
                        output_ready.wait(min(0.2, max(0, join_deadline - time.monotonic())))
                for thread in (reader, writer):
                    if thread.ident is not None:
                        thread.join(timeout=max(0, join_deadline - time.monotonic()))
                pipe_left_open = reader.is_alive()
                stop_reading.set()
                # Closing a buffered pipe from here can wait on the lock held
                # by its blocked thread. Leave those pipes to their daemon owners.
                if not writer.is_alive():
                    process.stdin.close()
                if not reader.is_alive():
                    process.stdout.close()
            deliver_output()
            if not failures.empty():
                raise failures.get()
    except Exception as exc:
        raise ProcError(f"{args[0] if args else 'args'} (cwd={cwd}, "
                        f"stderr_path={stderr_path}): {exc}") from exc
    return ProcResult(process.returncode, timed_out, aborted,
                      time.monotonic() - started, pipe_left_open)
