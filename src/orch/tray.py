"""Tray status, persistent notification tracking, and Windows tray integration."""

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import partial
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
import threading
from typing import Any
import webbrowser

from orch import autopilot, winfocus
from orch.attention import light_group
from orch.config import Config, ConfigError, load_config
from orch.launch import console_python
from orch.locks import read_text_with_retry
from orch.proc import process_created
from orch.server_state import live_process, read_state
from orch.store import TaskStore, _replace_with_retry
from orch.web import api


@dataclass
class TraySummary:
    needs_me: int
    failed: int
    running: int
    waiting: int
    tasks: list[dict[str, Any]]


def summarize(tasks: list[dict[str, Any]]) -> TraySummary:
    counts: Counter[str] = Counter()
    attention = []
    state_priority = {"awaiting_human": 1, "awaiting_review": 2}
    for task in tasks:
        group = light_group(task)
        counts[group] += 1
        if group in {"needs me", "failed"}:
            priority = 0 if group == "failed" else state_priority.get(task["state"], 3)
            attention.append((priority, task["id"], task))
    attention.sort(key=lambda item: (item[0], item[1]))
    return TraySummary(counts["needs me"], counts["failed"], counts["running"], counts["waiting"],
                       [task for _, _, task in attention[:10]])


def tooltip(summary: TraySummary) -> str:
    parts = [f"{count} {label}" for count, label in (
        (summary.needs_me, "need you"), (summary.failed, "failed"),
        (summary.running, "running"), (summary.waiting, "queued"),
    ) if count]
    title = "orch: " + (", ".join(parts) or "idle")
    return title if len(title) <= 127 else title[:126] + "…"


def icon_color(summary: TraySummary) -> str:
    if summary.failed:
        return "red"
    if summary.needs_me:
        return "yellow"
    if summary.running:
        return "green"
    return "grey"


_COLORS = {"red": (190, 40, 45), "yellow": (250, 201, 56),
           "green": (46, 160, 85), "grey": (128, 128, 128)}


def render_icon(summary: TraySummary, size: int = 64) -> Any:
    from PIL import Image, ImageDraw, ImageFont

    color = icon_color(summary)
    image = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(image)
    draw.ellipse((0, 0, size - 1, size - 1), fill=_COLORS[color])
    count = summary.failed + summary.needs_me
    if count:
        label = "9+" if count > 9 else str(count)
        try:
            font = ImageFont.load_default(size=max(1, size // 2))
        except TypeError:
            font = ImageFont.load_default()
        left, top, right, bottom = draw.textbbox((0, 0), label, font=font)
        draw.text(((size - right - left) / 2, (size - bottom - top) / 2), label,
                  font=font, fill="white" if color == "red" else "black")
    return image


@dataclass(frozen=True)
class Notification:
    title: str
    message: str
    key: str


def _parked_prefix(run: dict[str, Any]) -> str:
    return f"autopilot:{run['project']}:{run['milestone']}:parked:{run.get('started', '')}:"


class NotificationTracker:
    def __init__(self, path: Path, kinds: Iterable[str]) -> None:
        self.path = path
        self.kinds = set(kinds)
        self._lock = threading.Lock()
        self._seen: dict[str, str] = {}
        self._muted = False
        self._first_update = False
        try:
            data = json.loads(read_text_with_retry(path))
        except FileNotFoundError:
            self._first_update = True
        except (OSError, ValueError, RecursionError):
            pass
        else:
            if isinstance(data, dict):
                seen = data.get("seen")
                if isinstance(seen, dict):
                    self._seen = {key: ts for key, ts in seen.items() if isinstance(ts, str)}
                self._muted = data.get("muted") is True

    def _save(self, seen: dict[str, str], muted: bool) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                  prefix=".notify-state-", delete=False)
        try:
            with temp:
                json.dump({"seen": seen, "muted": muted}, temp)
            os.replace(temp.name, self.path)
        finally:
            Path(temp.name).unlink(missing_ok=True)

    @property
    def muted(self) -> bool:
        with self._lock:
            return self._muted

    @muted.setter
    def muted(self, muted: bool) -> None:
        with self._lock:
            self._save(self._seen, muted)
            self._muted = muted

    def _current(self, tasks: list[dict[str, Any]], quota_blocks: list[dict[str, Any]],
                 runs: list[dict[str, Any]]) -> Iterable[tuple[Notification, str]]:
        parked = {task_id for run in runs for task_id in run.get("parked", {})}
        # Resume clears the parked list until selection has revisited each task.
        for run in runs:
            if run["status"] == "running":
                prefix = _parked_prefix(run)
                parked.update(key.removeprefix(prefix) for key in self._seen if key.startswith(prefix))
        # The task view may see the failure one poll before the loop parks it.
        active = {run.get("current_task") for run in runs
                  if run["status"] == "running" and not run.get("dead")}
        for task in tasks:
            kind = task["state"]
            task_id = task["id"]
            message = f"{task.get('project') or ''}: {task.get('title') or ''}"
            if (task_id not in parked and task_id not in active and kind in self.kinds
                    and kind in {"awaiting_review", "awaiting_human", "failed"}):
                key = f"{task_id}:{kind}"
                title = f"{task_id} {kind.replace('_', ' ')}"
                if kind in {"awaiting_review", "failed"}:
                    key += f":{task.get('round', 0)}"
                if kind == "failed":
                    reason = next((alert.removeprefix("failed:") for alert in task.get("alerts", [])
                                   if alert.startswith("failed:")), "unknown")
                    title += f" ({reason})"
                yield Notification(title, message, key), task_id
            if "driver_dead" in self.kinds and task.get("driver_dead"):
                yield Notification(f"{task_id} driver died", message, f"{task_id}:driver_dead"), task_id
        for run in runs:
            milestone = run["milestone"]
            for task_id, reason in run.get("parked", {}).items():
                title = f"Autopilot {milestone} parked {task_id} ({reason})"
                yield Notification(title, run["project"], _parked_prefix(run) + task_id), task_id
            status = run["status"]
            if run.get("dead") and run.get("restart_status") not in {"pending", "restarting"}:
                status = "dead"
            if status in {"completed", "stopped", "dead"}:
                title = f"Autopilot {milestone} {status}"
                if status == "stopped":
                    title += f" ({run['stop_reason']})"
                updated = run.get("updated") or run.get("started", "")
                key = f"autopilot:{run['project']}:{milestone}:{status}:{updated}"
                yield Notification(title, run["project"], key), milestone
        if "quota" in self.kinds:
            for block in quota_blocks:
                worker, until = block["worker"], block["until"]
                clock = datetime.fromisoformat(until).strftime("%H:%M")
                yield (Notification(f"{worker} quota exhausted until {clock}", block["message"],
                                    f"quota:{worker}:{until}"), block.get("task") or worker)

    def update(self, tasks: list[dict[str, Any]], quota_blocks: list[dict[str, Any]],
               autopilot_runs: Iterable[dict[str, Any]] = ()) -> list[Notification]:
        runs = list(autopilot_runs) if "autopilot" in self.kinds else []
        with self._lock:
            current = {notice.key: (notice, label) for notice, label in self._current(tasks, quota_blocks, runs)}
            now = datetime.now(timezone.utc).isoformat()
            seen = {key: self._seen.get(key, now) for key in current}
            # A manual resume briefly clears the list. Remember notices until
            # the run is replaced, including across tray and process restarts.
            prefixes = tuple(_parked_prefix(run) for run in runs)
            seen.update((key, ts) for key, ts in self._seen.items() if key.startswith(prefixes))
            new = [entry for key, entry in current.items() if key not in self._seen]
            silent = self._first_update or self._muted
            if self._first_update or seen != self._seen:
                self._save(seen, self._muted)
                self._seen = seen
                self._first_update = False
        if silent:
            return []
        # Preserve the usual batching for task alerts. A batch must not
        # swallow individual parking notices or the run's final notification.
        other = [(notice, label) for notice, label in new if not notice.key.startswith("autopilot:")]
        if len(other) > 3:
            labels = list(dict.fromkeys(label for _, label in other))
            summary = Notification(f"orch: {len(other)} tasks need you", ", ".join(labels[:5]), "summary")
            return [summary, *(notice for notice, _ in new if notice.key.startswith("autopilot:"))]
        return [notice for notice, _ in new]


@dataclass(frozen=True)
class TuiInstance:
    pid: int
    pid_created: float
    config: str
    console_hwnd: int | None
    windows_terminal: bool
    started: str


def _write_tui_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with temp:
            json.dump(data, temp)
        _replace_with_retry(Path(temp.name), path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def register_tui(config: Config) -> Path:
    pid = os.getpid()
    path = config.server.data_dir / "tui" / f"{pid}.json"
    created = process_created(pid)
    if created is None:
        raise OSError(f"{path}: cannot identify process {pid}")
    entry = TuiInstance(pid, created, str(config.path.resolve()), winfocus.console_hwnd(),
                        "WT_SESSION" in os.environ, datetime.now(timezone.utc).isoformat())
    path.with_suffix(".request.json").unlink(missing_ok=True)
    _write_tui_file(path, asdict(entry))
    return path


def unregister_tui(path: Path) -> None:
    for target in (path, path.with_suffix(".request.json"), path.with_suffix(".pending")):
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass


def take_tui_request(path: Path) -> tuple[str, str] | None:
    request = path.with_suffix(".request.json")
    pending = path.with_suffix(".pending")
    try:
        request.replace(pending)
        try:
            data = json.loads(read_text_with_retry(pending))
        finally:
            pending.unlink(missing_ok=True)
        if (isinstance(data, dict) and isinstance(data.get("project"), str)
                and isinstance(data.get("task"), str)):
            return data["project"], data["task"]
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _latest_tui(data_dir: Path, config_path: Path) -> TuiInstance | None:
    latest = None
    for path in (data_dir / "tui").glob("*.json"):
        if not path.stem.isdecimal():
            continue
        try:
            entry = TuiInstance(**json.loads(read_text_with_retry(path)))
            if (str(entry.pid) != path.stem or not isinstance(entry.pid, int) or entry.pid <= 0
                    or live_process(entry.pid, entry.pid_created) is None):
                unregister_tui(path)
                continue
            if Path(entry.config) != config_path:
                continue
            if (not isinstance(entry.started, str) or not isinstance(entry.windows_terminal, bool)
                    or (entry.console_hwnd is not None and not isinstance(entry.console_hwnd, int))):
                unregister_tui(path)
                continue
            if latest is None or entry.started > latest.started:
                latest = entry
        except OSError:
            continue
        except (ValueError, TypeError, OverflowError, RecursionError):
            unregister_tui(path)
    return latest


def tui_command(config_path: Path, project: str | None, *,
                which: Callable[[str], str | None] = shutil.which) -> tuple[list[str], int]:
    command = [console_python(), "-m", "orch.cli", "--config", str(config_path), "tui"]
    if project is not None:
        command.extend(["--project", project])
    if which("wt.exe"):
        return ["wt.exe", "-w", "orch", "new-tab", "--title", "orch", *command], 0
    return command, getattr(subprocess, "CREATE_NEW_CONSOLE", 0)


def open_tui(config_path: Path, project: str | None = None, task: str | None = None, *,
             data_dir: Path | None = None) -> None:
    try:
        if data_dir is None:
            data_dir = load_config(config_path).server.data_dir
        entry = _latest_tui(data_dir, config_path.resolve())
        if entry is None:
            reason = "no live TUI for this config"
        elif not winfocus.focus_window(entry.pid, entry.console_hwnd, entry.windows_terminal):
            reason = f"cannot focus TUI (pid {entry.pid}): window unavailable or foreground denied"
        else:
            if project and task:
                try:
                    _write_tui_file(data_dir / "tui" / f"{entry.pid}.request.json", {
                        "project": project, "task": task, "ts": datetime.now(timezone.utc).isoformat(),
                    })
                except OSError as exc:
                    print(f"orch tray: cannot send TUI request: {exc}", file=sys.stderr)
            return
    except (ConfigError, OSError, ValueError) as exc:
        reason = str(exc)
    print(f"orch tray: {reason}; opening a new TUI", file=sys.stderr)
    try:
        command, flags = tui_command(config_path, project)
        options: dict[str, Any] = {"creationflags": flags, "close_fds": True}
        if not flags:
            options.update(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.name != "nt":
            options["start_new_session"] = True
        # CREATE_NEW_CONSOLE supplies fresh console handles for the interactive TUI.
        subprocess.Popen(command, **options)
    except (OSError, ValueError) as exc:
        print(f"orch tray: cannot open TUI: {exc}", file=sys.stderr)


def check_dependencies() -> None:
    from PIL import Image, ImageDraw, ImageFont  # noqa: F401
    import pystray  # noqa: F401


@dataclass(frozen=True)
class _MenuItem:
    text: str
    action: Callable[[], None] | tuple["_MenuItem", ...]
    default: bool = False
    enabled: bool = True
    checked: Callable[[], bool] | None = None


def _native_menu(items: tuple[_MenuItem, ...], pystray: Any) -> Any:
    def native_item(item: _MenuItem) -> Any:
        def activate(icon: Any, selected: Any) -> None:
            assert not isinstance(item.action, tuple)
            item.action()

        def checked(selected: Any) -> bool:
            assert item.checked is not None
            return item.checked()

        action = _native_menu(item.action, pystray) if isinstance(item.action, tuple) else activate
        return pystray.MenuItem(item.text, action, default=item.default, enabled=item.enabled,
                                checked=checked if item.checked is not None else None)

    return pystray.Menu(*(native_item(item) for item in items))


def run_tray(config: Config, *, stop: threading.Event, url: str,
             request_stop: Callable[[], None], interval: float = 5.0,
             icon_factory: Callable[..., Any] | None = None) -> None:
    """Refresh tray state while the backend runs its Windows message loop."""
    if stop.is_set():
        return
    native = icon_factory is None
    if native:
        import pystray

        icon_factory = pystray.Icon

    store = TaskStore(config.server.data_dir)
    tracker = NotificationTracker(config.server.data_dir / "notify-state.json", config.server.notify)
    config_path = config.path.resolve()

    def toggle_notifications() -> None:
        try:
            tracker.muted = not tracker.muted
        except OSError as exc:
            print(f"orch tray: cannot save notification settings: {exc}", file=sys.stderr)

    def restart_server() -> None:
        from orch.cli import spawn_restart

        try:
            state = read_state(config.server.data_dir, restart_defaults=config.server)
            if state is None or state.pid != os.getpid():
                print("orch tray: cannot identify the running server", file=sys.stderr)
                return
            spawn_restart(config, state)
            request_stop()
        except OSError as exc:
            print(f"orch tray: cannot restart server: {exc}", file=sys.stderr)

    def menu(summary: TraySummary) -> Any:
        tasks = tuple(_MenuItem(
            f"{task['id']}  {task['state']}  {(task.get('title') or '')[:40]}",
            partial(open_tui, config_path, task.get("project"), task["id"], data_dir=config.server.data_dir),
        ) for task in summary.tasks)
        items = (
            _MenuItem("Open TUI", partial(open_tui, config_path, data_dir=config.server.data_dir), default=True),
            _MenuItem("Open dashboard", lambda: (webbrowser.open(url), None)[1]),
            _MenuItem(f"Needs you ({summary.failed + summary.needs_me})",
                      tasks or (_MenuItem("Nothing needs you", lambda: None, enabled=False),)),
            _MenuItem("Notifications", toggle_notifications, checked=lambda: not tracker.muted),
            _MenuItem("Restart server", restart_server),
            _MenuItem("Stop server", request_stop),
        )
        return _native_menu(items, pystray) if native else items

    summary = summarize([])
    assert icon_factory is not None
    icon = icon_factory("orch", icon=render_icon(summary), title=tooltip(summary), menu=menu(summary))
    ready = threading.Event()
    finished = threading.Event()

    def setup(active_icon: Any) -> None:
        try:
            if native:
                active_icon.visible = True
        finally:
            ready.set()

    def run_icon() -> None:
        try:
            icon.run(setup)
        except Exception as exc:
            print(f"orch tray: {exc}", file=sys.stderr)
        finally:
            finished.set()
            ready.set()

    thread = threading.Thread(target=run_icon, name="orch-tray-icon")
    thread.start()
    try:
        ready.wait()
        while not stop.is_set() and not finished.is_set():
            try:
                tasks = api.list_tasks(config, store)
                quotas = api.quota_status(config)
                summary = summarize(tasks)
                icon.icon = render_icon(summary)
                icon.title = tooltip(summary)
                icon.menu = menu(summary)
                icon.update_menu()
                runs = autopilot.list_runs(config, abort=stop)
                if stop.is_set():
                    break
                for notice in tracker.update(tasks, quotas, runs):
                    icon.notify(notice.message, notice.title)
            except Exception as exc:
                print(f"orch tray: refresh failed: {exc}", file=sys.stderr)
            stop.wait(interval)
    finally:
        try:
            if not finished.is_set():
                icon.stop()
        finally:
            thread.join()
