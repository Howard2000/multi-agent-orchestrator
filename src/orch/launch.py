"""Detached background processes for the CLI and server."""

from collections.abc import Sequence
from pathlib import Path
import subprocess
import sys
from typing import Any

from orch.config import Config
from orch.proc import process_created
from orch.store import StoreError, TaskRecord


def console_python() -> str:
    """The console interpreter for background children, even when running under pythonw.

    A pythonw (GUI) process ignores CREATE_NO_WINDOW and has no console, so every
    console program it starts (codex, git, MSBuild) would open a visible window.
    """
    executable = Path(sys.executable)
    if executable.name.lower() == "pythonw.exe" and executable.with_name("python.exe").is_file():
        return str(executable.with_name("python.exe"))
    return sys.executable


def background_options() -> dict[str, Any]:
    """Popen options for a process that outlives its launcher without any window."""
    if sys.platform != "win32":
        return {"start_new_session": True}
    # A hidden console, not DETACHED_PROCESS: the venv python.exe is a redirector,
    # and a console-less redirector makes the real interpreter (and every console
    # child: codex, git, MSBuild) open a visible window. Descendants inherit this
    # hidden console instead.
    return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}


def spawn_breakaway(command: Sequence[str], **options: Any) -> subprocess.Popen[bytes]:
    """Leave the launcher's Windows job if allowed, retaining the other launch options."""
    if sys.platform == "win32":
        options["creationflags"] = options.get("creationflags", 0) | subprocess.CREATE_BREAKAWAY_FROM_JOB
    try:
        return subprocess.Popen(command, **options)
    except PermissionError as exc:
        if sys.platform != "win32" or exc.winerror != 5:
            raise
        options["creationflags"] &= ~subprocess.CREATE_BREAKAWAY_FROM_JOB
        return subprocess.Popen(command, **options)


def launch_driver(config: Config, record: TaskRecord) -> int:
    # The child waits for the parent to persist its PID before reading metadata.
    handoff = record.dir / "driver.launch"
    try:
        handoff.touch()
        options = background_options()
        with (record.dir / "driver.log").open("ab") as log:
            process = subprocess.Popen(
                [console_python(), "-m", "orch.cli", "--config", str(config.path.resolve()),
                 "_drive", record.id], cwd=Path.cwd(), stdin=subprocess.DEVNULL,
                stdout=log, stderr=log, **options,
            )
        record.update(pid=process.pid, pid_created=process_created(process.pid), foreground_command=None)
        return process.pid
    except OSError as exc:
        raise StoreError(f"{record.id}: cannot launch driver: {exc}") from exc
    finally:
        handoff.unlink(missing_ok=True)
