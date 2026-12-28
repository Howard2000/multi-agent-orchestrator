"""Local human confirmation shared by the command line and approval windows."""

import sys
from typing import TextIO


class ConfirmationError(Exception):
    """Confirmation cannot be offered on these streams or with these options."""


class Declined(ConfirmationError):
    """The person did not type the requested answer."""


def _is_console(stream: TextIO) -> bool:
    try:
        if sys.platform == "win32":
            import ctypes
            import msvcrt

            handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
            mode = ctypes.c_ulong()
            return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
        return stream.isatty()
    except (AttributeError, OSError, ValueError):
        return False


def require_console(output: TextIO) -> None:
    if not _is_console(sys.stdin) or not _is_console(output):
        raise ConfirmationError(
            "Confirmation requires console input and output. If using Git Bash (mintty), "
            "try Windows Terminal or the TUI. Scripts need approvals.allow_yes: true to use --yes."
        )


def check_yes(allowed: bool) -> None:
    if not allowed:
        raise ConfirmationError(
            "--yes is disabled. Set approvals.allow_yes: true in the configuration to enable it for scripts, "
            "or confirm in a terminal without --yes, use the TUI or ask via orch request-approval."
        )


def require_person(prompt: str, expected: str) -> None:
    require_console(sys.stdout)
    try:
        # Write to exactly the stream checked above, even with a readline hook.
        print(prompt, end="", flush=True)
        answer = input("")
    except (EOFError, OSError, ValueError, KeyboardInterrupt):
        answer = None
    if answer != expected:
        raise Declined("Confirmation declined: id did not match")
