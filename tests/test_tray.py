"""Tray presentation, notification state, and runtime without a Windows tray."""

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from orch import autopilot, cli, terminal, tray, winfocus
from orch.config import parse_config
from orch.proc import process_created
from orch.tray import Notification, NotificationTracker, TraySummary, icon_color, summarize, tooltip
from test_autopilot import Scenario, change_restart_config, dead_run, scenario
from test_pipeline import pipeline_env


def task(task_id: str, state: str, **fields: Any) -> dict[str, Any]:
    return {"id": task_id, "state": state, "project": "demo", "title": "A task", "round": 1, **fields}


@pytest.mark.parametrize(("states", "title", "color"), [
    ([], "orch: idle", "grey"),
    (["coding"], "orch: 1 running", "green"),
    (["queued"], "orch: 1 queued", "grey"),
    (["awaiting_review"], "orch: 1 need you", "yellow"),
    (["failed"], "orch: 1 failed", "red"),
    (["awaiting_review", "awaiting_human", "failed", "coding", "building", "testing", "queued"],
     "orch: 2 need you, 1 failed, 3 running, 1 queued", "red"),
])
def test_summary(states: list[str], title: str, color: str) -> None:
    summary = summarize([task(str(i), state) for i, state in enumerate(states)])
    assert tooltip(summary) == title
    assert icon_color(summary) == color


def test_attention_order_and_limit() -> None:
    tasks = [
        task("B", "awaiting_review"), task("F", "draft", alerts=["budget"]), task("D", "awaiting_human"),
        task("C", "failed"), task("A", "coding", driver_dead=True), task("E", "awaiting_review"),
        *(task(f"Z-{i:02}", "draft", alerts=["audit"]) for i in range(10)),
    ]
    summary = summarize(tasks)
    assert (summary.needs_me, summary.failed, summary.running, summary.waiting) == (14, 2, 0, 0)
    assert [row["id"] for row in summary.tasks] == [
        "A", "C", "D", "B", "E", "F", "Z-00", "Z-01", "Z-02", "Z-03",
    ]
    long_title = tooltip(replace(summary, needs_me=10**130))
    assert len(long_title) == 127 and long_title.endswith("…")


@pytest.mark.parametrize(("state", "color", "ink"), [
    ("draft", (128, 128, 128), None), ("coding", (46, 160, 85), None),
    ("awaiting_human", (250, 201, 56), (0, 0, 0)), ("failed", (190, 40, 45), (255, 255, 255)),
])
def test_render_icon(state: str, color: tuple[int, int, int], ink: tuple[int, int, int] | None) -> None:
    pytest.importorskip("PIL")
    image = tray.render_icon(summarize([task("O-001", state)]))
    assert image.size == (64, 64) and image.mode == "RGBA"
    assert image.getpixel((0, 0))[3] == 0
    if ink is None:
        assert image.getpixel((32, 32)) == (*color, 255)
    else:
        assert image.getpixel((32, 10)) == (*color, 255)
        assert (*ink, 255) in list(image.crop((16, 16, 48, 48)).getdata())


def test_review_notifications_seed_repeat_and_reappear(tmp_path: Path) -> None:
    path = tmp_path / "notify-state.json"
    existing, review = task("O-001", "awaiting_review"), task("O-002", "awaiting_review")
    tracker = NotificationTracker(path, ["awaiting_review"])
    assert tracker.update([existing], []) == []
    state = json.loads(path.read_text(encoding="utf-8"))
    assert state["muted"] is False and set(state["seen"]) == {"O-001:awaiting_review:1"}

    tracker = NotificationTracker(path, ["awaiting_review"])
    assert tracker.update([existing, review], []) == [
        Notification("O-002 awaiting review", "demo: A task", "O-002:awaiting_review:1"),
    ]
    assert tracker.update([existing, review], []) == []
    review["round"] += 1
    key = "O-002:awaiting_review:2"
    assert [notice.key for notice in tracker.update([existing, review], [])] == [key]
    assert tracker.update([existing, {**review, "state": "changes_requested"}], []) == []
    assert [notice.key for notice in tracker.update([existing, review], [])] == [key]


def test_notifications_summary_and_persisted_mute(tmp_path: Path) -> None:
    path = tmp_path / "notify-state.json"
    kinds = ["awaiting_human"]
    tracker = NotificationTracker(path, kinds)
    assert tracker.update([], []) == []
    rows = [task(f"O-00{i}", "awaiting_human") for i in range(1, 7)]
    notifications = tracker.update(rows[:5], [])
    assert len(notifications) == 1
    assert notifications[0].title == "orch: 5 tasks need you"
    assert notifications[0].message == "O-001, O-002, O-003, O-004, O-005"
    tracker.muted = True
    tracker = NotificationTracker(path, kinds)
    assert tracker.muted is True
    assert tracker.update(rows, []) == []
    tracker.muted = False
    tracker = NotificationTracker(path, kinds)
    assert tracker.muted is False and tracker.update(rows, []) == []


def test_notification_state_retries_permission_error(tmp_path: Path) -> None:
    path = tmp_path / "notify-state.json"
    with patch.object(Path, "read_text", side_effect=[PermissionError(), '{"seen": {}, "muted": true}']):
        assert NotificationTracker(path, []).muted is True


def test_notifications_quota_failed_driver_and_kind_filter(tmp_path: Path) -> None:
    path = tmp_path / "notify-state.json"
    tracker = NotificationTracker(path, ["failed", "driver_dead", "quota"])
    assert tracker.update([], []) == []
    until = "2026-12-10T15:05:00+08:00"
    quota = {"worker": "codex", "until": until, "message": "Rate limited", "task": "O-004"}
    tasks = [task("O-001", "failed", alerts=["failed:build"]), task("O-002", "coding", driver_dead=True),
             task("O-003", "awaiting_human")]
    assert tracker.update(tasks, [quota]) == [
        Notification("O-001 failed (build)", "demo: A task", "O-001:failed:1"),
        Notification("O-002 driver died", "demo: A task", "O-002:driver_dead"),
        Notification("codex quota exhausted until 15:05", "Rate limited", f"quota:codex:{until}"),
    ]
    assert tracker.update(tasks, [quota]) == []
    later = {**quota, "until": "2026-12-10T15:10:00+08:00"}
    assert [notice.key for notice in tracker.update(tasks, [later])] == [f"quota:codex:{later['until']}"]
    disabled = NotificationTracker(path, [])
    assert disabled.update(tasks, [quota]) == []
    assert json.loads(path.read_text(encoding="utf-8"))["seen"] == {}


@pytest.mark.parametrize("contents", ["{?", "[]", '{"seen": null, "muted": "yes"}'])
def test_corrupt_notification_state(tmp_path: Path, contents: str) -> None:
    path = tmp_path / "notify-state.json"
    path.write_text(contents, encoding="utf-8")
    tracker = NotificationTracker(path, ["awaiting_human"])
    assert tracker.muted is False
    assert [notice.key for notice in tracker.update([task("O-001", "awaiting_human")], [])] == [
        "O-001:awaiting_human",
    ]


def test_tui_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = tmp_path / "orch config.yaml"
    monkeypatch.setattr(tray, "console_python", lambda: "console-python")
    monkeypatch.setattr(subprocess, "CREATE_NEW_CONSOLE", 16, raising=False)

    terminal_path = tmp_path / "wt.exe"
    terminal_path.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("PATHEXT", ".EXE")
    python = ["console-python", "-m", "orch.cli", "--config", str(config_path), "tui"]
    assert tray.tui_command(config_path, "demo") == (
        [str(terminal_path), "-w", "orch", "new-tab", "--title", "orch", *python, "--project", "demo"], 0)
    assert terminal.window_command(python) == (
        [str(terminal_path), "-w", "new", "new-tab", "--title", "orch", *python], 0)
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert tray.tui_command(config_path, None) == (python, 16)
    monkeypatch.delattr(subprocess, "CREATE_NEW_CONSOLE")
    assert tray.tui_command(config_path, "demo") == (
        [*python, "--project", "demo"], 0)


def test_terminal_pid_walks_ancestors() -> None:
    with patch.object(winfocus.psutil, "Process") as process:
        process.return_value.parents.return_value = [
            SimpleNamespace(pid=12, name=lambda: "python.exe"),
            SimpleNamespace(pid=34, name=lambda: "pwsh.exe"),
            SimpleNamespace(pid=56, name=lambda: "WindowsTerminal.exe"),
        ]
        assert winfocus.terminal_pid(42) == 56
        process.assert_called_once_with(42)


def test_open_tui_registry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "orch.yaml"
    registry = tmp_path / "tui"
    registry.mkdir()
    pid = os.getpid()
    path = registry / f"{pid}.json"
    entry = dict(pid=pid, pid_created=process_created(pid), config=str(config.resolve()),
                 console_hwnd=42, windows_terminal=False, started="2026-01-01T01:00:00+00:00")
    with (patch.object(winfocus, "focus_window", return_value=True) as focus,
          patch.object(subprocess, "Popen") as spawn):
        tray.open_tui(config, data_dir=tmp_path)
        spawn.assert_called_once()
        assert "no live TUI" in capsys.readouterr().err
        path.write_text(json.dumps(dict(entry, pid_created=0)), encoding="utf-8")
        tray.open_tui(config, data_dir=tmp_path)
        assert not path.exists()
        path.write_text(json.dumps(dict(entry, config=str(tmp_path / "other.yaml"))), encoding="utf-8")
        tray.open_tui(config, data_dir=tmp_path)
        assert path.exists() and spawn.call_count == 3
        focus.assert_not_called()
        spawn.reset_mock()
        path.write_text(json.dumps(entry), encoding="utf-8-sig")
        older = dict(entry, pid=os.getppid(), pid_created=process_created(os.getppid()),
                     started="2025-01-01T00:00:00+00:00")
        (registry / f"{older['pid']}.json").write_text(json.dumps(older), encoding="utf-8")
        tray.open_tui(config, data_dir=tmp_path)
        focus.assert_called_once_with(pid, 42, False)
        spawn.assert_not_called()
        focus.return_value = False
        tray.open_tui(config, "demo", "T-1", data_dir=tmp_path)
        spawn.assert_called_once()
        assert spawn.call_args.args[0][-2:] == ["--project", "demo"]
        assert "cannot focus TUI" in capsys.readouterr().err
        assert not path.with_suffix(".request.json").exists()


def test_open_tui_launch_failure_is_logged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:
    command = ["wt.exe"]
    monkeypatch.setattr(tray, "tui_command", lambda *_: (command, 0))

    def fail(args: list[str], **options: Any) -> None:
        assert args == command
        assert options["creationflags"] == 0 and options["close_fds"]
        assert options["stdin"] == options["stdout"] == options["stderr"] == subprocess.DEVNULL
        raise OSError("terminal unavailable")

    monkeypatch.setattr(subprocess, "Popen", fail)
    tray.open_tui(tmp_path / "orch.yaml")
    assert "orch tray: cannot open TUI: terminal unavailable" in capsys.readouterr().err


class FakeIcon:
    def __init__(self, name: str, *, icon: Any, title: str, menu: tuple) -> None:
        self.name = name
        self.icon = icon
        self.title = title
        self.menu = menu
        self.initial_menu = menu
        self.stopped = threading.Event()
        self.notified = threading.Event()
        self.notifications: list[tuple[str, str]] = []
        self.menu_updates = 0
        self.run_thread: threading.Thread | None = None

    def run(self, setup: Any) -> None:
        self.run_thread = threading.current_thread()
        setup(self)
        assert self.stopped.wait(2)

    def stop(self) -> None:
        self.stopped.set()

    def notify(self, message: str, title: str) -> None:
        self.notifications.append((message, title))
        self.notified.set()

    def update_menu(self) -> None:
        self.menu_updates += 1


def test_run_tray(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    config = parse_config({
        "version": 1, "server": {"data_dir": "data"}, "codex": {"wrapper": "fake"},
        "profiles": {"default": {"model": "fake", "effort": "low"}},
    }, tmp_path / "orch.yaml")
    fake_store = object()
    monkeypatch.setattr(tray, "TaskStore", lambda _: fake_store)
    monkeypatch.setattr(tray, "render_icon", icon_color)
    monkeypatch.setattr(tray.api, "quota_status", lambda _: [])
    opened_dashboards: list[str] = []
    registry = tray.register_tui(config)
    monkeypatch.setattr(winfocus, "focus_window", lambda *args: True)
    monkeypatch.setattr(tray.webbrowser, "open", opened_dashboards.append)
    refresh_count = 0
    title = "Attention " * 5

    def list_tasks(active_config: Any, store: Any) -> list[dict[str, Any]]:
        nonlocal refresh_count
        assert active_config is config and store is fake_store
        refresh_count += 1
        if refresh_count == 1:
            raise OSError("temporary read error")
        if refresh_count == 2:
            return []
        return [task("O-001", "awaiting_human", title=title)]

    monkeypatch.setattr(tray.api, "list_tasks", list_tasks)
    icons = []
    created = threading.Event()

    def factory(name: str, **kwargs: Any) -> FakeIcon:
        icon = FakeIcon(name, **kwargs)
        icons.append(icon)
        created.set()
        return icon

    stop, requested = threading.Event(), threading.Event()
    state = SimpleNamespace(pid=os.getpid())
    restarts = []
    monkeypatch.setattr(tray, "read_state", lambda directory, **kwargs: state)
    monkeypatch.setattr(cli, "spawn_restart", lambda active, old: restarts.append((active, old, requested.is_set())))
    url = "http://127.0.0.1:8765/"
    thread = threading.Thread(target=tray.run_tray, args=(config,), kwargs={
        "stop": stop, "url": url, "request_stop": requested.set, "interval": 0.001, "icon_factory": factory,
    }, daemon=True)
    thread.start()
    try:
        assert created.wait(1)
        icon = icons[0]
        assert icon.notified.wait(1)
        assert icon.title == "orch: 1 need you" and icon.icon == "yellow"
        assert icon.menu_updates >= 2
        assert icon.notifications == [(f"demo: {title}", "O-001 awaiting human")]
        assert icon.initial_menu[2].text == "Needs you (0)"
        empty = icon.initial_menu[2].action[0]
        assert empty.text == "Nothing needs you" and empty.enabled is False
        tui, dashboard, needs_you, notifications, restart_server, stop_server = icon.menu
        assert [item.text for item in icon.menu] == [
            "Open TUI", "Open dashboard", "Needs you (1)", "Notifications", "Restart server", "Stop server",
        ]
        assert tui.default
        tui.action()
        request = registry.with_suffix(".request.json")
        assert not request.exists()
        dashboard.action()
        entry = needs_you.action[0]
        assert entry.text == f"O-001  awaiting_human  {title[:40]}"
        entry.action()
        jump = json.loads(request.read_text(encoding="utf-8"))
        assert jump["project"] == "demo" and jump["task"] == "O-001" and jump["ts"]
        assert opened_dashboards == [url]
        assert notifications.checked()
        notifications.action()
        assert not notifications.checked()
        restart_server.action()
        assert restarts == [(config, state, False)] and requested.is_set()
        requested.clear()
        stop_server.action()
        assert requested.is_set()
    finally:
        stop.set()
        thread.join(1)
    assert not thread.is_alive()
    assert icon.stopped.is_set() and icon.run_thread is not None and not icon.run_thread.is_alive()
    assert "orch tray: refresh failed: temporary read error" in capsys.readouterr().err


def test_autopilot_notifications(tmp_path: Path) -> None:
    path = tmp_path / "notify-state.json"
    tracker = NotificationTracker(path, ["autopilot"])
    tracker.update([], [])
    run = dict(project="demo", milestone="M1", status="running", updated="t1", stop_reason=None)
    assert tracker.update([], [], [run]) == []
    run.update(status="stopped", updated="t2", stop_reason="blocked:A")
    assert tracker.update([], [], [run]) == [
        Notification("Autopilot M1 stopped (blocked:A)", "demo", "autopilot:demo:M1:stopped:t2")]
    assert NotificationTracker(path, ["autopilot"]).update([], [], [run]) == []
    run.update(status="completed", updated="t3", stop_reason="completed")
    assert tracker.update([], [], [run]) == [
        Notification("Autopilot M1 completed", "demo", "autopilot:demo:M1:completed:t3")]
    assert NotificationTracker(path, []).update([], [], [run]) == []


def test_parked_notifications(tmp_path: Path) -> None:
    path = tmp_path / "notify-state.json"
    kinds = ["autopilot", "awaiting_review", "failed"]
    tracker = NotificationTracker(path, kinds)
    run = dict(project="demo", milestone="M1", started="t0", status="running", updated="t1", current_task="A")
    tracker.update([], [], [run])
    tasks = [task("A", "awaiting_review"), task("B", "failed")]
    assert tracker.update(tasks[:1], [], [run]) == []
    run.update(parked={"A": "audit_violation", "B": "dependency_change"}, current_task="C", updated="t2")
    assert [n.title for n in tracker.update(tasks, [], [run])] == [
        "Autopilot M1 parked A (audit_violation)", "Autopilot M1 parked B (dependency_change)"]
    tracker = NotificationTracker(path, kinds)
    assert tracker.update(tasks, [], [dict(run, updated="t3")]) == []
    assert tracker.update(tasks, [], [dict(run, parked={})]) == []
    run.update(status="stopped", stop_reason="parked:A,B", updated="t4")
    assert [n.title for n in tracker.update(tasks, [], [run])] == ["Autopilot M1 stopped (parked:A,B)"]
    assert tracker.update(tasks, [], [run]) == []
    run.update(started="t5", parked={"A": "audit_violation", "B": "worker_error", "C": "worker_error"},
               updated="t6", stop_reason="max_failures:A,B,C")
    assert len(tracker.update(tasks, [], [run])) == 4


def test_dead_notifications_follow_restart_settings(scenario: Scenario) -> None:
    config = scenario.env.config
    dead_run(scenario)
    tracker = NotificationTracker(config.server.data_dir / "notify-state.json", ["autopilot"])
    tracker.update([], [])
    original = config.path.read_text(encoding="utf-8")
    with patch.object(autopilot, "read_state", return_value=SimpleNamespace(schedule_interval=5, pid=1)):
        for setting in (0, "data_dir_changed", "invalid_config"):
            change_restart_config(config, setting)
            notice, = tracker.update([], [], autopilot.list_runs(config))
            assert notice.title == "Autopilot M1 dead"
            config.path.write_text(original, encoding="utf-8")
            assert tracker.update([], [], autopilot.list_runs(config)) == []
            assert autopilot.list_runs(config)[0]["restart_status"] == "pending"


def test_dead_autopilot_notifications(tmp_path: Path) -> None:
    tracker = NotificationTracker(tmp_path / "notify-state.json", ["autopilot"])
    tracker.update([], [])
    run = dict(project="demo", milestone="M1", status="running", updated="t1", dead=True)
    for status in ("pending", "restarting"):
        assert tracker.update([], [], [dict(run, restart_status=status)]) == []
    run["restart_status"] = "limit"
    assert tracker.update([], [], [run]) == [
        Notification("Autopilot M1 dead", "demo", "autopilot:demo:M1:dead:t1")]
    assert tracker.update([], [], [run]) == []
