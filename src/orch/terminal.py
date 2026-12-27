"""Launch interactive orch commands with fresh terminal handles."""

import os
import subprocess
import sys
from typing import Any

from orch import programs


def has_desktop() -> bool:
    if sys.platform != "win32":
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))

    import ctypes

    # A service can have a console but its window station is invisible.
    user = ctypes.windll.user32
    user.GetProcessWindowStation.restype = ctypes.c_void_p
    station = ctypes.c_void_p(user.GetProcessWindowStation())
    flags = (ctypes.c_ulong * 3)()  # USEROBJECTFLAGS, last field is dwFlags
    return bool(user.GetUserObjectInformationW(station, 1, ctypes.byref(flags), ctypes.sizeof(flags), None)
                and flags[2] & 1)  # UOI_FLAGS, WSF_VISIBLE


def window_command(command: list[str], *, window: str = "new") -> tuple[list[str], int]:
    if terminal := programs.resolve("wt.exe"):
        return [str(terminal), "-w", window, "new-tab", "--title", "orch", *command], 0
    if window == "new" and os.name != "nt":
        for program in ("x-terminal-emulator", "xterm"):
            if terminal := programs.resolve(program):
                return [str(terminal), "-e", *command], 0
        raise OSError("No terminal emulator available")
    return command, getattr(subprocess, "CREATE_NEW_CONSOLE", 0)


def open_window(command: list[str], flags: int) -> None:
    options: dict[str, Any] = {"creationflags": flags, "close_fds": True}
    if not flags:
        options.update(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name != "nt":
        options["start_new_session"] = True
    # CREATE_NEW_CONSOLE supplies fresh handles. A terminal launcher may exit
    # immediately, so callers must not use its PID to track the window.
    subprocess.Popen(command, **options)
