"""Windows console and foreground-window operations for the tray."""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path

import psutil


SW_RESTORE = 9
MB_ICONERROR = 0x10
MB_TOPMOST = 0x40000


def console_hwnd() -> int | None:
    if os.name != "nt":
        return None
    get_console = ctypes.windll.kernel32.GetConsoleWindow
    get_console.restype = wintypes.HWND
    return get_console()


def terminal_pid(pid: int) -> int | None:
    try:
        for parent in psutil.Process(pid).parents():
            if parent.name().casefold() == "windowsterminal.exe":
                return parent.pid
    except (OSError, psutil.Error):
        pass
    return None


def _terminal_window(pid: int) -> int | None:
    user = ctypes.windll.user32
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, wintypes.LPDWORD]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    windows: list[tuple[int, str]] = []

    @callback
    def collect(hwnd: int, param: int) -> bool:
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(1024)
            user.GetWindowTextW(hwnd, title, len(title))
            windows.append((hwnd, title.value.casefold()))
        return True

    if not user.EnumWindows(collect, 0) or not windows:
        return None
    return next((hwnd for hwnd, title in windows if "orch" in title), windows[0][0])


def focus_window(pid: int, console_hwnd: int | None, windows_terminal: bool) -> bool:
    """Raise the TUI window; Windows Terminal may keep another tab selected."""
    if os.name != "nt":
        return False
    hwnd = console_hwnd
    if windows_terminal:
        owner = terminal_pid(pid)
        hwnd = _terminal_window(owner) if owner else None
    if not hwnd:
        return False
    user = ctypes.windll.user32
    user.IsIconic.argtypes = [wintypes.HWND]
    user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user.SetForegroundWindow.argtypes = [wintypes.HWND]
    if user.IsIconic(hwnd):
        user.ShowWindow(hwnd, SW_RESTORE)
    return bool(user.SetForegroundWindow(hwnd))


def show_restart_error(reason: str, log_path: Path) -> None:
    if os.name == "nt":
        ctypes.windll.user32.MessageBoxW(None, f"{reason}\n\nLog: {log_path}", "orch server",
                                       MB_ICONERROR | MB_TOPMOST)
