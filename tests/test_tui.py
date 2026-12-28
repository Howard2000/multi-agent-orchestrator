"""Viewer projections, both data paths, and interactive confirmation."""

import ast
import asyncio
import builtins
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from threading import Thread
from unittest.mock import Mock, patch

import psutil
import pytest

# textual is the optional extra orch[tui]; without it these tests are skipped.
pytest.importorskip("textual")

from textual.pilot import Pilot
from textual.style import Style
from textual.widgets import DataTable

from orch import cli, ops
from orch.config import (BuildSpec, CheckSpec, Config, ConfigError, Limits, Profile, Project, Routing, ServerConfig,
                         load_config)
from orch.quota import block_worker, clear_worker
from orch.server_state import ServerState, remove_state, write_state
from orch.states import State
from orch.store import TaskStore
from orch.taskspec import parse_task
from orch.tui import data
from orch.tui.pages import (diff_segments, display_command, filtered_events, human_duration, log_rows,
                            overview_phases, parse_diff, timeline_rows)
from orch.scheduler import RUNNING_STATES
from orch.tui.view import (View, filter_tasks, heartbeat, key_hints, light, load_views, needs_me, overview, sort_tasks,
                           sparkline, spinner_frame)
from orch.web import api, server
from orch.worktree import git
from test_worktree import init_repo


def test_key_hints() -> None:
    hints = [("submit", "s submit"), ("abort", "x abort")]
    content = key_hints(hints)
    assert str(content) == "s submit   x abort"
    assert [(span.start, span.end, span.style.meta) for span in content.spans] == [
        (0, 8, {"@click": "app.submit"}), (11, 18, {"@click": "app.abort"}),
    ]

    content = key_hints([("", "[ / ]"), ("move_task(1)", "] next")], separator="\n")
    assert content.plain == "[ / ]\n] next"
    assert [(span.start, span.end, span.style.meta) for span in content.spans] == [
        (6, 12, {"@click": "app.move_task(1)"}),
    ]


def test_help_covers_bindings() -> None:
    from textual.binding import Binding
    from orch.tui.app import OrchApp
    from orch.tui.chart import ProjectChart
    from orch.tui.detail import FileList, PageTabs
    from orch.tui.dialogs import HELP_KEYS

    display_forms = {
        "slash": "/", "comma": ",", "question_mark": "?",
        "left_square_bracket": "[", "right_square_bracket": "]", "escape": "Esc",
        "ctrl+s": "Ctrl+S", "ctrl+z": "Ctrl+Z", "plus": "+", "equals_sign": "=", "minus": "-",
        "left": "←", "right": "→", "home": "Home", "down": "↓", "enter": "Enter",
        **{str(digit): "1–9" for digit in range(1, 10)},
    }
    tokens = {token for keys, _ in HELP_KEYS for token in keys.replace("/", " ").split()}
    if any(keys == "/" or keys.startswith("/ ") for keys, _ in HELP_KEYS):
        tokens.add("/")
    assert {"v", "A"} <= tokens
    for widget in (OrchApp, ProjectChart, PageTabs, FileList):
        for binding in widget.BINDINGS:
            keys = binding.key if isinstance(binding, Binding) else binding[0]
            for key in keys.split(","):
                assert display_forms.get(key, key) in tokens, (widget.__name__, key)


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    demo = Project("demo", init_repo(tmp_path, monkeypatch), "main", tmp_path / "wt", planning_dir=tmp_path)
    profiles = {p: Profile(p, "model", "high") for p in ("quick", "deep")}
    return Config(tmp_path / "orch.yaml", ServerConfig(data_dir=tmp_path / "data"), {}, profiles, [],
                  Routing([], "quick"), Limits(max_parallel_workers=0),
                  {"demo": demo, "other": replace(demo, name="other")})


def spec(config: Config, task_id: str, title: str, project: str = "demo") -> Path:
    directory = config.project(project).tasks_dir
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"spec-{task_id}.md"
    path.write_text(f"---\nid: {task_id}\nproject: {project}\ntitle: {title}\n---\n", encoding="utf-8-sig")
    return path


@pytest.mark.parametrize(("values", "width", "unicode", "ascii"), [
    ([0, 0, 0], 3, "▁▁▁", "..."),
    ([0, 1, 2, 3, 4, 5, 6, 7], 8, "▁▂▃▄▅▆▇█", "._-~=+*#"),
    ([0, None, 7], 3, "▁ █", ". #"),
    ([7], 3, "  █", "  #"),
    ([100, 1, 7], 2, "▂█", "_#"),
])
def test_sparkline(values: list[float | None], width: int, unicode: str, ascii: str) -> None:
    assert sparkline(values, width) == unicode
    assert sparkline(values, width, "ascii") == ascii


def test_heartbeat() -> None:
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    recent = (now - timedelta(seconds=2.9)).isoformat()
    old = (now - timedelta(seconds=16)).isoformat()
    data = {"schedule_interval": 5, "last_tick": recent, "started": old}

    def status(info: dict | None, since: float | None = None, animation: bool = True,
               glyphs: str = "unicode") -> tuple[str, str, str]:
        return heartbeat(info, now=now, since_tick_s=since, animation=animation, glyphs=glyphs)

    assert status(None) == ("○", "dim", "not running")
    assert status(None, glyphs="ascii") == ("o", "dim", "not running")
    assert status({"schedule_interval": 0}) == ("●", "dim", "scheduler off")
    assert status(data, 0.59) == ("●", "bold green", "tick 2s ago")
    assert status(data, 0.59, glyphs="ascii") == ("*", "bold green", "tick 2s ago")
    assert status(data, 0.6, glyphs="ascii") == (".", "dim green", "tick 2s ago")
    assert status(data, 0.1, animation=False) == ("●", "dim green", "tick 2s ago")
    assert status(dict(data, last_tick_error="failure"), 0.2) == ("●", "bold orange", "tick 2s ago · tick error")
    assert status(dict(data, last_tick_error="failure")) == ("●", "dim orange", "tick 2s ago · tick error")
    assert status(dict(data, last_tick=old), 0.1) == ("●", "bold red", "stalled 16s")
    assert status(dict(data, last_tick=None), animation=False, glyphs="ascii") == ("X", "bold red", "stalled 16s")
    assert status(dict(data, last_tick=(now + timedelta(seconds=4)).isoformat())) == ("●", "dim green", "tick 0s ago")
    assert status(dict(data, schedule_interval=10, last_tick=old)) == ("●", "dim green", "tick 16s ago")
    assert status(dict(data, schedule_interval=1, last_tick=old)) == ("●", "bold red", "stalled 16s")


@pytest.mark.parametrize(("states", "symbol", "style"), [
    (["draft"], "○", "grey50"), (["awaiting_human", "awaiting_review"], "◆", "bold yellow"),
    (["preparing"], "⡀", "green"), (["coding"], "⣄", "green"), (["auto_review"], "⣿", "green"),
    (["building"], "⣦", "green"), (["testing", "checking"], "⣷", "green"), (["fixing"], "⣄", "orange"),
    (["queued", "changes_requested", "review_passed"], "◐", "blue"), (["failed"], "✕", "red"),
    (["merged"], "✓", "dim green"), (["abandoned"], "–", "dim grey50"),
    (["approved"], "◇", "cyan"),
])
def test_lights(states: list[str], symbol: str, style: str) -> None:
    for state in states:
        assert light({"state": state}, animation=False) == (symbol, style)
        for alert in ("over_budget", "budget", "audit", "driver_dead"):
            dead = alert == "driver_dead" and state in RUNNING_STATES
            expected = ("orange" if dead else style if state in {"failed", "approved", "merged", "abandoned"}
                        else "bold yellow")
            assert light({"state": state, "alerts": [alert]}, animation=False)[1] == expected


def test_spinner_and_dead_driver() -> None:
    phases = {"preparing": "⡀⢀", "coding": "⣄⣠", "building": "⣦⣴", "testing": "⣷⣾", "checking": "⣷⣾",
              "fixing": "⣄⣠", "auto_review": "⣿⣿"}
    for state, frames in phases.items():
        task = {"state": state}
        assert "".join(light(task, frame)[0] for frame in range(4)) == frames * 2
        assert spinner_frame(3, False, state) == frames[0]
        assert "".join(light(task, frame, glyphs="ascii")[0] for frame in range(4)) == "|/-\\"
    assert light({"state": "fixing"}, 3, False, "ascii") == ("|", "orange")
    dead = {"state": "coding", "driver_dead": True, "alerts": ["stalled"]}
    assert "".join(light(dead, frame)[0] for frame in range(5)) == "◜◝◞◟◜"
    assert light(dead, 3, False) == ("◜", "orange")
    assert light(dead, glyphs="ascii") == ("?", "orange")
    for state in ("queued", "coding"):
        paused = {"state": state, "quota_until": "2026-12-15T00:00:00+00:00"}
        assert light(paused, 3) == ("⧗", "blue")
        assert light(paused, glyphs="ascii") == ("~", "blue")
    assert light({"state": "draft", "alerts": ["stalled"]})[0] == "○"
    for state, symbol in {"awaiting_review": "!", "queued": ".", "failed": "x", "merged": "v", "approved": "+",
                          "draft": "o", "abandoned": "-"}.items():
        assert light({"state": state}, glyphs="ascii")[0] == symbol


def test_timed_lights() -> None:
    attention = {"state": "awaiting_human"}
    waiting = {"state": "queued"}
    with patch("orch.tui.view.time.monotonic") as clock:
        shades = []
        for index in range(9):
            clock.return_value = index / 4
            expected = "dim yellow" if index % 4 >= 2 else "bold yellow"
            assert light(attention, 7) == ("◆", expected)
            symbol, shade = light(waiting, 7)
            assert symbol == "◐"
            shades.append(shade)
            assert light(attention, animation=False) == ("◆", "bold yellow")
            assert light(waiting, animation=False) == ("◐", "blue")
        assert 3 <= len(set(shades)) <= 4 and shades[0] == shades[-1]


def test_glyph_config(tmp_path: Path) -> None:
    path = tmp_path / "orch.yaml"
    base = "version: 1\ncodex: {wrapper: codex}\nprofiles: {quick: {model: model, effort: high}}\n"
    path.write_text(base, encoding="utf-8")
    assert load_config(path).tui.glyphs == "unicode"
    for glyphs in ("ascii", "unicode"):
        path.write_text(base + f"tui: {{glyphs: {glyphs}}}\n", encoding="utf-8")
        assert load_config(path).tui.glyphs == glyphs
    path.write_text(base + "tui: {glyphs: emoji}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"tui\.glyphs"):
        load_config(path)


def test_overview_review_and_skipped_phases(config: Config) -> None:
    task = {"project": "demo", "state": "testing", "round": 2}
    detail = {"meta": {"round": 2}, "events": [
        {"type": "state", "round": number, "to": "fixing"} for number in (1, 2, 2)]}
    for state in ("building", "testing", "checking"):
        task["state"] = state
        bright, dim = overview_phases(config, task, detail)
        assert bright.plain == f" {state} · round 2 · fix 2/4\nprepare ✓ ── code ✓ ── check ● ── review ○"
        assert bright.plain == dim.plain and not bright.is_same(dim)
    task["state"] = "coding"
    assert overview_phases(config, task, detail)[0].plain.endswith("code ● ── check – ── review ○")
    project = config.project("demo")
    project.checks = [CheckSpec("lint", "lint")]
    assert overview_phases(config, task, detail)[0].plain.endswith("code ● ── check ○ ── review ○")
    project.validation = "agent+verify"
    assert overview_phases(config, task, detail)[0].plain.endswith("code ● ── verify ○ ── review ○")
    project.validation = "auto"
    project.checks = None
    project.build = BuildSpec("build")
    for state in ("auto_review", "awaiting_review", "review_passed", "awaiting_human", "approved"):
        task["state"] = state
        phases = overview_phases(config, task, detail)[0]
        marker = "●" if state in {"auto_review", "awaiting_review"} else "✓"
        assert phases.plain.endswith(f"check ✓ ── review {marker}")
    for state in ("merged", "failed", "draft"):
        task["state"] = state
        assert "\n" not in overview_phases(config, task, detail)[0].plain


@pytest.mark.parametrize(("acceptance", "mark"), [
    ([], "–"), (["check: lint"], "○"), ([{"check": "lint"}], "○"),
])
def test_overview_requested_checks(config: Config, acceptance: list, mark: str) -> None:
    config.project("demo").checks = [CheckSpec("lint", "lint", run="requested")]
    backend = data.LocalBackend(config)
    task_spec = parse_task(spec(config, "T-4", "Validation"))
    task_spec.source = None
    task_spec.acceptance = acceptance
    record = backend.store.create(task_spec, "deep")
    record.update(state="coding", round=1)
    task, = backend.list_tasks()
    bright, dim = overview_phases(config, task, backend.task_detail(record.id))
    assert f"check {mark}" in bright.plain and bright.plain == dim.plain


def test_overview_session_path(config: Config) -> None:
    task = {"id": "T-1", "state": "coding"}
    path = r"C:\Users\me\.codex\sessions\2026\12\15\rollout-2026-12-15T10-02-11-0199a3c4-session.jsonl"
    session = {"session": "0199a3c4-session", "rounds": [1, 2, 3], "profiles": ["quick"],
               "restarted": False, "running": True, "path": path}
    detail = {"meta": {"title": "Example", "project": "demo"}, "events": [],
              "depends_on": [], "sessions": [session]}
    lines = overview(config, task, detail, []).splitlines()
    expected = ["Sessions", "  0199a3c4 · r1–r3 · quick · running"]
    assert lines[lines.index("Sessions"):] == [*expected, f"    {path}"]
    session["path"] = None
    lines = overview(config, task, detail, []).splitlines()
    assert lines[lines.index("Sessions"):] == expected


def test_filter_and_sort() -> None:
    rows = [dict(id=id_, state=state, title=title, created="2026-01-0" + created,
                 updated="2026-02-0" + updated) for id_, state, title, created, updated in [
                     ("A", "queued", "Fix build", "1", "4"), ("B", "awaiting_review", "Test", "3", "2"),
                     ("C", "failed", "Fix tests", "4", "1"), ("D", "merged", "Fix tests", "2", "3")]]
    for order, expected in [("attention", "BCAD"), ("id", "ABCD"), ("created", "CBDA"), ("updated", "ADBC")]:
        assert "".join(t["id"] for t in sort_tasks(rows, order)) == expected
    assert [t["id"] for t in filter_tasks(rows, View(text="FIX", groups=["failed", "done"]))] == ["C"]
    assert [t["id"] for t in filter_tasks(rows, View(text="d", groups=["done"], show_done=True))] == ["D"]


def test_local_backend(config: Config) -> None:
    backend = data.LocalBackend(config)
    path = spec(config, "T-4", "A task")
    assert backend.projects() == ["demo", "other"] and backend.submittable("demo") == [path]
    assert backend.submit(path, profile="deep")["state"] == "queued"
    assert backend.list_tasks()[0]["id"] == "T-4" and backend.list_agents() == []
    assert backend.slots()["projects"]["demo"]["waiting"] == 1
    assert backend.task_sessions("T-4") == []
    assert backend.submittable("demo") == [] and backend.server() is None
    assert backend.task_detail("T-4")["meta"]["profile"] == "deep"
    assert backend.abort("T-4")["state"] == "abandoned"
    assert [(e["action"], e["by"]) for e in backend.store.load("T-4").events.read({"human"})] == [
        ("submit", "tui"), ("abort", "tui")]


def test_overview_from_persisted_events(config: Config) -> None:
    backend = data.LocalBackend(config)
    path = spec(config, "T-4", "Validation")
    task_spec = parse_task(path)
    task_spec.source = None
    task_spec.depends_on = ["T-1"]
    record = backend.store.create(task_spec, "deep")
    record.update(round=2, tokens_billable=100, budget_base=70)
    record.events.append("check", name="build", round=1, ok=False)
    record.events.append("check", name="build", round=2, ok=True)
    record.events.append("check", round=2, name="build", ok=False, source="integration")
    record.events.append("check", round=2, name="suite", exit=1)
    record.events.append("check", round=2, name="unit", ok=True, flaky=True)
    record.events.append("audit", round=2, violations=[], changed=["app.py"])
    record.events.append("review", round=2, verdict="pass")
    record.events.append("error", round=2, message="failure", hint="retry")
    task, = backend.list_tasks()
    summary = overview(config, task, backend.task_detail("T-4"), [task, {"id": "T-1", "state": "merged"}])
    assert "main (project default)" in summary
    record.update(base_branch="topic/recorded")
    assert "→ topic/recorded\n" in overview(config, task, backend.task_detail("T-4"), [task])
    for field in ("100 total · 30 /", "Checks   build passed, build failed (integration), suite failed, unit passed (flaky)",
                  "failure · retry", "app.py",
                  "T-1 (merged)", "1 · last verdict pass", "model / high"):
        assert field in summary


def test_preferences_retry_permission_error(tmp_path: Path) -> None:
    path = tmp_path / "tui-state.json"
    with patch.object(Path, "read_text", side_effect=[PermissionError(), '{"project": "demo", "views": {}}']):
        assert load_views(path) == ("demo", {})


@pytest.mark.parametrize("raw", ["broken", "[]", '{"views": {"demo": {"groups": true}}}'])
def test_bad_preferences(tmp_path: Path, raw: str) -> None:
    path = tmp_path / "tui-state.json"
    path.write_text(raw, encoding="utf-8-sig")
    assert load_views(path) == ("", {})


def test_live_backend_and_http_boundary(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    path = spec(config, "T-1", "Live")
    assert type(data.choose_backend(config)) is data.LocalBackend
    with server.make_server(config, host="127.0.0.1", port=0, token="secret", schedule_interval=0) as httpd:
        thread = Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            state = ServerState(os.getpid(), psutil.Process().create_time(), "127.0.0.1", httpd.server_port,
                                f"http://127.0.0.1:{httpd.server_port}/", "secret", "", "", "", 0)
            write_state(config.server.data_dir, state)
            backend = data.choose_backend(config)
            assert isinstance(backend, data.ServerBackend)
            assert backend.list_tasks() == [] and backend.list_agents() == []
            assert backend.server()["pid"] == os.getpid()
            assert backend.submit(path)["state"] == "queued"
            assert backend.task_detail("T-1")["meta"]["title"] == "Live"
            assert backend.list_tasks()[0]["id"] == "T-1"
            record = backend.store.load("T-1")
            record.events.append("agent_turn", round=1, session="session-live", profile="quick")
            assert backend.slots()["projects"]["demo"]["waiting"] == 1
            assert backend.task_sessions("T-1")[0]["session"] == "session-live"
            with pytest.raises(api.APIError) as exc:
                backend._request("tasks/T-1/approve", {})
            assert exc.value.status == 404
            for route in ("settings", "config", "projects/demo/settings", "projects/demo/config"):
                with pytest.raises(api.APIError) as denied:
                    backend._request(route, {})
                assert denied.value.status in (404, 405)
            approve = Mock()
            monkeypatch.setattr(ops, "approve", approve)
            backend.approve("T-1", merge=True, permits=["audit:1:demo"])
            approve.assert_called_once_with(config, backend.store, "T-1", by="tui", merge=True,
                                            permits=["audit:1:demo"])
        finally:
            remove_state(config.server.data_dir)
            httpd.shutdown()
            thread.join()
    assert type(data.choose_backend(config)) is data.LocalBackend
    tree = ast.parse(Path(server.__file__).read_text(encoding="utf-8-sig"))
    assert all(getattr(node, attr, "") != "approve" for node in ast.walk(tree)
               for attr in ("id", "attr", "name"))


def test_missing_textual(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    original = builtins.__import__
    monkeypatch.delitem(sys.modules, "orch.tui.app", raising=False)

    def missing(name: str, *args: object, **kwargs: object) -> object:
        if name.startswith("textual"):
            raise ImportError("No textual", name="textual")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing)
    assert cli.main(["tui"]) == 2
    assert capsys.readouterr().err.strip() == "orch tui needs textual. Run scripts/install.ps1 or uv sync in a clone."


def test_interactive(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("textual")
    from textual.widgets import Button, Checkbox, DataTable, Input, Select, Static, Tab
    from orch.tui.app import OrchApp
    from orch.tui.dialogs import HelpDialog

    store = TaskStore(config.server.data_dir)
    for task_id, title, state, project in [
        ("D-1", "First draft", State.DRAFT, "demo"), ("T-2", "Second task", State.AWAITING_HUMAN, "demo"),
        ("F-3", "Third task", State.FAILED, "other")]:
        record = store.create(parse_task(spec(config, task_id, title, project)), "quick")
        record.update(state=state)
    preview = ops.ApprovalPreview("T-2", "Second task", "demo", "orch/T-2", "main", "one.py",
                                  1, 0, "pass", 10, merge_method="rebase", current_branch="other",
                                  not_ready_reason="D:/repo is on branch other",
                                  findings=[ops.Finding("path:demo", "Forbidden change [demo]")])
    monkeypatch.setattr(ops, "approval_preview", Mock(return_value=preview))
    approve = Mock(return_value=ops.Approved("T-2", "abc", "approved.patch", False, None, False, []))
    monkeypatch.setattr(ops, "approve", approve)
    reopen = Mock(return_value=ops.Submitted("F-3", "queued", None, True, 0, 0, ""))
    monkeypatch.setattr(ops, "reopen", reopen)

    async def exercise() -> None:
        app = OrchApp(config)
        async with app.run_test(size=(120, 34)) as pilot:
            await until(lambda: app.populated and not app.reading)
            await pilot.pause()
            assert str(app.query_one("#project-0", Tab).label) == "All 3"
            assert str(app.query_one("#project-1", Tab).label) == "demo 2"
            table = app.query_one(DataTable)
            assert table.row_count == 3 and app.view.selected == "T-2"
            bar = str(app.query_one("#actions", Static).content)
            assert "a approve" in bar and "r reopen" not in bar
            approve_offset = (1 + bar.index("a approve"), 0)
            app.writing = True
            await pilot.click("#actions", offset=approve_offset)
            assert app.screen is app.main_screen
            app.writing = False

            await pilot.press("?")
            assert isinstance(app.screen, HelpDialog)
            await pilot.click(app.main_screen.query_one("#actions"), offset=approve_offset)
            assert app.check_action("approve", ()) is False
            assert isinstance(app.screen, HelpDialog)
            await pilot.press("escape")

            await pilot.click("#actions", offset=approve_offset)
            assert app.screen.query_one("#approve", Button)
            await pilot.press("escape")
            await pilot.press("a")
            await pilot.pause()
            button = app.screen.query_one("#approve", Button)
            assert "Forbidden change [demo]" in str(app.screen.query_one("#findings", Static).content)
            assert button.disabled
            merge = app.screen.query_one("#merge", Checkbox)
            assert not merge.value and str(button.label) == "Approve (no merge)"
            warning = app.screen.query_one("#merge-warning", Static)
            assert warning.display and warning.content == preview.not_ready_reason
            merge.value = True
            await pilot.pause()
            assert str(button.label) == "Approve & merge"
            merge.value = False
            await pilot.press("t", "-", "2")
            assert button.disabled
            app.screen.query_one(Input).value = "T-2"
            await pilot.pause()
            assert not button.disabled
            await pilot.click("#approve")
            await pilot.pause()
            approve.assert_called_once_with(config, app.store, "T-2", merge=False, by="tui", permits=["path:demo"])
            await pilot.press("o")
            assert app.view.sort == "id" and [r["id"] for r in app.visible_tasks] == ["D-1", "F-3", "T-2"]
            await pilot.press("up")
            await pilot.pause()
            assert "Third task" in str(app.query_one("#overview", Static).content)
            assert "a approve" not in str(app.query_one("#actions", Static).content)
            await pilot.press("r")
            app.screen.query_one("#reason", Input).value = "retry"
            app.screen.query_one("#profile", Select).value = "deep"
            await pilot.click("#confirm")
            await pilot.pause()
            assert reopen.call_args.args[2] == "F-3"
            assert reopen.call_args.kwargs["profile"] == "deep" and reopen.call_args.kwargs["by"] == "tui"
            assert reopen.call_args.kwargs["reason"] == "retry"
            await pilot.press("p", "/", "d", "r", "a", "f", "t", "enter")
            assert app.project == "demo" and table.row_count == 1 and app.view.selected == "D-1"
            await pilot.press("A", "o", "h", "q")
        saved = json.loads(app.state_path.read_text(encoding="utf-8"))
        assert saved["project"] == "demo"
        restored = OrchApp(config)
        async with restored.run_test(size=(120, 34)):
            await until(lambda: restored.populated and not restored.reading)
            assert restored.view == View(selected="D-1", text="draft", sort="id", show_done=True, animation=False)
            assert restored.query_one(DataTable).row_count == 1

    asyncio.run(exercise())


def test_separate_merge_dialog(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from textual.widgets import Button, Checkbox, Input, Select, Static
    from orch.tui.app import OrchApp

    store = TaskStore(config.server.data_dir)
    record = store.create(parse_task(spec(config, "T-2", "Second task")), "quick")
    record.update(state=State.AWAITING_HUMAN)
    preview = ops.ApprovalPreview(record.id, "Second task", "demo", "orch/T-2", "main", "one.py",
                                  1, 0, "pass", 10, current_branch="main", merge_ready=True)
    monkeypatch.setattr(ops, "approval_preview", Mock(return_value=preview))
    merge_preview = ops.MergePreview(record.id, "orch/T-2", "main", "rebase", "D:/repo", "main",
                                     True, None, "one.py")
    monkeypatch.setattr(ops, "merge_preview", Mock(return_value=merge_preview))
    merge = Mock(return_value=ops.Merged(record.id, "squash", "abc", "D:/repo"))
    monkeypatch.setattr(ops, "merge", merge)

    async def exercise() -> None:
        app = OrchApp(config, store)
        async with app.run_test(size=(120, 34)) as pilot:
            await pilot.pause()
            await pilot.press("a")
            await pilot.pause()
            assert app.screen.query_one("#merge", Checkbox).value
            assert str(app.screen.query_one("#approve", Button).label) == "Approve & merge"
            await pilot.press("escape")
            record.transition(State.APPROVED)
            app.refresh_data()
            await pilot.pause()
            assert "m merge" in str(app.query_one("#actions", Static).content)
            assert "Approved, not merged — press m to merge" in str(app.query_one("#overview", Static).content)
            assert filter_tasks(app.tasks, View(groups=["approved"])) == app.tasks
            assert filter_tasks(app.tasks, View(groups=["needs me"])) == []
            await pilot.press("m")
            await pilot.pause()
            assert "one.py" in str(app.screen.query_one("#preview", Static).content)
            assert app.screen.query_one(Select).value == "rebase"
            app.screen.query_one(Select).value = "squash"
            app.screen.query_one(Input).value = record.id.lower()
            await pilot.pause()
            assert app.screen.query_one("#merge", Button).disabled
            app.screen.query_one(Input).value = record.id
            await pilot.pause()
            await pilot.click("#merge")
            await pilot.pause()
            merge.assert_called_once_with(config, store, record.id, method="squash", by="tui")

    asyncio.run(exercise())


def test_submit_abort_groups_and_poll_error(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("textual")
    from textual.widgets import Button, Checkbox, Input, Select, SelectionList, Static
    from orch.tui.app import OrchApp

    path = spec(config, "T-7", "Submit me")
    path.write_text(path.read_text(encoding="utf-8-sig").replace("title:", "base_branch: topic/spec\ntitle:"),
                    encoding="utf-8")
    git(["branch", "topic/tui"], config.project("demo").repo)

    async def exercise() -> None:
        app = OrchApp(config)
        async with app.run_test(size=(95, 32)) as pilot:
            await pilot.press("s")
            app.screen.query_one(Select).value = "demo"
            await pilot.click("#confirm")
            app.screen.query_one("#spec", Select).value = str(path)
            await pilot.pause()
            base = app.screen.query_one("#base-branch", Input)
            assert base.value == "topic/spec"
            app.screen.query_one("#profile", Select).value = "deep"
            app.screen.query_one(Checkbox).value = True
            await pilot.click("#confirm")
            # Submits run in a worker and refresh the list afterwards; on a slow CI runner one
            # frame is not enough, so wait for the outcome (bounded by `until`'s timeout).
            error = app.screen.query_one("#submit-error", Static)
            await until(lambda: "topic/spec" in str(error.content))
            await pilot.pause()
            base.value = "topic/tui"
            confirm = app.screen.query_one("#confirm", Button)
            # Textual ignores a second click while the first press animation is active.
            await until(lambda: not confirm.disabled and not confirm.has_class("-active"))
            assert await pilot.click(confirm)
            await pilot.pause()
            await until(lambda: app.task is not None and app.task["profile"] == "deep")
            assert app.backend.store.load("T-7").meta["base_branch"] == "topic/tui"
            await pilot.press("f")
            app.screen.query_one(SelectionList).select("waiting")
            await pilot.click("#confirm")
            assert app.view.groups == ["waiting"]
            await pilot.press("x", "escape")
            assert app.backend.store.load("T-7").state == State.QUEUED
            with monkeypatch.context() as patch:
                patch.setattr(data.LocalBackend, "list_tasks", Mock(side_effect=OSError("read interrupted")))
                app.refresh_data()
                await app.workers.wait_for_complete()
                assert app.task["id"] == "T-7" and "read interrupted" in str(app.query_one("#status", Static).content)
            await pilot.press("x")
            await pilot.click("#confirm")
            await until(lambda: app.backend.store.load("T-7").state == State.ABANDONED)
            await until(lambda: not app.visible_tasks)
            await pilot.press("tab")
            assert app.query_one("#right").display
            await pilot.press("?", "escape")

    asyncio.run(exercise())


@pytest.mark.parametrize("state", ["merged", "abandoned"])
def test_finished_tasks_with_old_alerts_do_not_need_me(state: str) -> None:
    # Real data: merged tasks that once went over budget were counted as "needs me".
    task = {"state": state, "alerts": ["over_budget"], "over_budget": True}
    assert not needs_me(task)
    assert light(task)[0] == ("✓" if state == "merged" else "–")


PATCH = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1 +1 @@
-old
+new
diff --git a/b file b/b file
--- /dev/null
+++ b/b file
@@ -0,0 +1 @@
+second
"""


def test_diff_files_and_hunk_styles() -> None:
    a, b = parse_diff(PATCH, " a.py | 2 +-\n b file | 1 +")
    assert (a.path, a.additions, a.deletions) == ("a.py", 1, 1)
    assert (b.path, b.additions, b.deletions) == ("b file", 1, 0)
    styles = dict(diff_segments(a))
    for line, style in [("--- a/a.py", "bold"), ("@@ -1 +1 @@", "cyan"), ("-old", "red"), ("+new", "green")]:
        assert styles[line + "\n"] == style


def test_event_projections() -> None:
    events = [
        {"type": "state", "round": 1, "to": "coding", "ts": "2026-11-10T07:00:00Z"},
        {"type": "agent_event", "kind": "command", "cmd": "git status", "exit": 0},
        {"type": "agent_event", "kind": "file_change", "paths": ["a.py", "b.py"]},
        {"type": "agent_event", "kind": "error", "msg": "stream interrupted"},
        {"type": "state", "round": 1, "to": "building", "ts": "2026-11-10T07:00:10Z"},
        {"type": "check", "name": "build", "round": 1, "ok": False, "duration_s": 5},
        {"type": "check", "round": 2, "name": "unit", "ok": True, "flaky": True, "ts": "2026-11-10T07:00:20Z"},
    ]
    state, building, build, test = timeline_rows(events, 40)
    # Bars scale against working time (here the 10 s coding stretch), not the whole span.
    assert state.duration == 10 and state.blocks == 40 and state.style == "green"
    assert building.blocks == 0 and build.blocks == 20 and build.style == "red"
    assert build.label == "check build failed"
    assert test.round == 2 and test.label == "check unit passed (flaky)"
    feed = "\n".join(log_rows(events, "Finished"))
    for text in ["git status (exit 0)", "a.py, b.py", "stream interrupted", "check  build failed",
                 "check  unit passed (flaky)", "Finished"]:
        assert text in feed
    assert [n for n, _ in filtered_events(events, {"check"})] == [6, 7]
    assert filtered_events(events, set()) == []


@pytest.fixture
def live_server(config: Config) -> Iterator[data.ServerBackend]:
    with server.make_server(config, host="127.0.0.1", port=0, token="secret", schedule_interval=0) as httpd:
        thread = Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        state = ServerState(os.getpid(), psutil.Process().create_time(), "127.0.0.1", httpd.server_port,
                            f"http://127.0.0.1:{httpd.server_port}/", "secret", "", "", "", 0)
        write_state(config.server.data_dir, state)
        try:
            yield data.ServerBackend(config, state)
        finally:
            remove_state(config.server.data_dir)
            httpd.shutdown()
            thread.join()


def test_stream_resume_and_http_artifacts(config: Config, live_server: data.ServerBackend) -> None:
    from contextlib import closing
    backend = live_server
    record = backend.store.create(parse_task(spec(config, "A", "Stream me")), "quick")
    record.round_path(1, "final.md").write_text("done", encoding="utf-8")
    patch = record.dir / "approved.patch"
    patch.write_text(PATCH, encoding="utf-8")
    record.update(patch=str(patch))
    assert backend.task_file("A", "rounds", "r1.final.md") == "done"
    assert backend.task_diff("A") == patch.read_bytes().decode("utf-8")
    assert backend.project_gantt("demo")["rows"][0]["id"] == "A"
    with closing(backend.stream()) as frames:
        assert next(frames)[0] == "ready"
        record.events.append("human", action="first")
        kind, first = next(frames)
        assert kind == "task-event" and first["task"] == "A" and first["event"]["action"] == "first"
        token = backend.last_token
    record.events.append("human", action="second")
    with closing(backend.stream(since=token)) as frames:
        assert next(frames)[0] == "ready"
        kind, second = next(frames)
        assert kind == "task-event" and second["line"] == first["line"] + 1
        assert second["event"]["action"] == "second"
    batch = backend.task_events("A", after=first["line"], types={"human"})
    assert batch == {"events": [second["event"]], "next": second["line"]}


async def until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(0.025)


def test_tray_registration_and_task_jump(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from textual.widgets import Tabs
    from orch.tui.app import OrchApp

    monkeypatch.setenv("WT_SESSION", "fake-session")
    store = TaskStore(config.server.data_dir)
    for task_id in ("A", "Z"):
        store.create(parse_task(spec(config, task_id, "Task", "other")), "quick")
    path = config.server.data_dir / "tui" / f"{os.getpid()}.json"
    request = path.with_suffix(".request.json")

    async def exercise() -> None:
        app = OrchApp(config, project="demo")
        async with app.run_test(size=(130, 36)) as pilot:
            await until(lambda: app.populated)
            entry = json.loads(path.read_text(encoding="utf-8"))
            assert entry["pid"] == os.getpid() and entry["pid_created"] == psutil.Process().create_time()
            assert entry["config"] == str(config.path.resolve()) and entry["windows_terminal"] is True
            assert entry["console_hwnd"] == 42 and datetime.fromisoformat(entry["started"])
            await pilot.press("g")
            assert app.view.mode == "gantt"
            request.write_text(json.dumps(dict(project="other", task="Z", ts="now")), encoding="utf-8-sig")
            app.refresh_data()
            await until(lambda: app.selected_id == "Z")
            await pilot.pause()
            assert not request.exists()
            assert app.project == "other" and app.query_one("#projects", Tabs).active == "project-2"
            assert app.view.mode == "tasks" and app.query_one("#modes", Tabs).active == "mode-tasks"
            assert app.visible_tasks[app.table.cursor_row]["id"] == "Z"

    with patch("orch.winfocus.console_hwnd", return_value=42):
        asyncio.run(exercise())
    assert not path.exists()


async def check_selection(pilot: Pilot, table: DataTable, color: str) -> None:
    table.focus()
    await pilot.pause()
    for focused in (True, False):
        assert table.has_focus == focused
        row = table.get_row_at(table.cursor_row)
        assert str(row[0]) == "▌"
        line = table.render_line(int(table.show_header) + table.cursor_row)
        bar = next(segment.style for segment in line if "▌" in segment.text)
        signal = next(segment.style for segment in line if str(row[1]) in segment.text)
        label = next(segment.style for segment in line if str(row[2]) in segment.text)
        assert bar.color == Style.parse("$accent").rich_style.color and bool(bar.dim) != focused
        assert signal.color == Style.parse(color).rich_style.color
        assert label.bold and label.bgcolor == table.rich_style.bgcolor
        if focused:
            table.blur()
            await pilot.pause()
    table.focus()
    await pilot.pause()


def test_phase_strip_and_animation(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from textual.containers import VerticalScroll
    from textual.widgets import Static
    from orch.tui.app import OrchApp

    config.project("demo").validation = "agent+verify"
    store = TaskStore(config.server.data_dir)
    store.create(parse_task(spec(config, "A", "Coding task")), "quick").update(state="coding", round=2)
    store.create(parse_task(spec(config, "B", "Draft")), "quick")
    fixing = store.create(parse_task(spec(config, "F", "Fixing task")), "quick")
    fixing.update(state="fixing", round=2)
    for number in (1, 2):
        fixing.events.append("state", round=number, to="fixing")
    monkeypatch.setattr(api, "driver_alive", lambda task: task.id in {"A", "F"})
    monkeypatch.setattr(data.LocalBackend, "list_agents", lambda self: [])

    async def exercise() -> None:
        app = OrchApp(config)
        app.view.sort = "id"
        async with app.run_test(size=(120, 24)) as pilot:
            await until(lambda: app.details is not None or app.read_warning)
            assert app.details is not None, app.query_one("#status", Static).content
            table = app.query_one("#tasks", DataTable)
            await check_selection(pilot, table, "green")
            assert str(table.get_cell("B", "bar")) == " "
            strip = app.query_one("#overview-strip", Static)
            body = app.query_one("#overview", Static)
            scroll = app.query_one("#page-scroll", VerticalScroll)
            assert "coding · round 2\nprepare ✓ ── code ● ── verify –" in str(strip.content)
            scroll.scroll_to(y=3, animate=False, immediate=True)
            await pilot.pause()
            offset = scroll.scroll_y
            assert offset > 0
            with patch.object(body, "update", wraps=body.update) as update, \
                    patch.object(table, "update_cell", wraps=table.update_cell) as cells:
                first = str(table.get_cell("A", "light"))
                assert str(strip.content).startswith(first)
                for _ in range(2):
                    app.advance_spinners()
                    second = str(table.get_cell("A", "light"))
                    assert {first, second} == {"⣄", "⣠"} and str(strip.content).startswith(second)
                    first = second
                await pilot.pause()
                assert scroll.scroll_y == offset
                update.assert_not_called()
                assert {call.args[:2] for call in cells.call_args_list} == {("A", "light"), ("F", "light")}
            await pilot.press("v")
            assert not app.view.animation and str(strip.content).startswith("⣄")
            await pilot.press("[")
            await app.workers.wait_for_complete()
            assert app.details is not None and app.details["meta"]["id"] == "F"
            assert "code ● (fix 1/4)" in str(strip.content)
            assert str(strip.content).startswith("⣄ fixing · round 2 · fix 1/4")
            await pilot.press("v")
            assert app.view.animation
            await pilot.resize_terminal(80, 28)
            selector = app.query_one("#selector", Static)
            assert selector.display
            frames = set()
            for _ in range(2):
                app.advance_spinners()
                symbol = str(table.get_cell("F", "light"))
                frames.add(symbol)
                assert symbol in str(selector.content) and str(strip.content).startswith(symbol)
            assert frames == {"⣄", "⣠"}

    asyncio.run(exercise())


def test_detail_pages_and_gantt(config: Config) -> None:
    from textual.widgets import DataTable, Markdown, OptionList, SelectionList, Static, Tabs
    from orch.tui.app import OrchApp

    store = TaskStore(config.server.data_dir)
    record = store.create(parse_task(spec(config, "A", "Detail task")), "quick")
    record.round_path(1, "final.md").write_text("Final answer", encoding="utf-8")
    (record.dir / "report.md").write_text("# Task report", encoding="utf-8")
    (record.dir / "reviews").mkdir()
    (record.dir / "reviews/r1.md").write_text("Review passed", encoding="utf-8")
    notes = config.project("demo").notes_dir
    notes.mkdir(parents=True)
    note = notes / "A.md"
    note.write_text("Handoff text", encoding="utf-8")
    record.events.append("handoff", path=str(note))
    record.events.append("check", name="build", round=1, ok=False, duration_s=4)
    record.events.append("agent_event", round=1, kind="command", cmd="dir", exit=0)
    patch = record.dir / "approved.patch"
    patch.write_text(PATCH, encoding="utf-8")
    record.update(patch=str(patch))
    store.create(parse_task(spec(config, "Z", "Other project", "other")), "quick")

    async def exercise() -> None:
        app = OrchApp(config)
        async with app.run_test(size=(130, 36)) as pilot:
            await until(lambda: app.details is not None)
            await pilot.press("p")
            assert app.view.selected == "A"
            tabs = app.query_one("#pages", Tabs)
            files = app.query_one("#files", OptionList)
            body = app.query_one("#page-text", Static)
            for page, expected in [("timeline", "Round 1"), ("log", "Final answer"), ("diff", "+new")]:
                tabs.active = "page-" + page
                await until(lambda exp=expected: exp in str(body.content))
            assert "Approved patch" in str(app.query_one("#page-title", Static).content)
            files.focus()
            await pilot.press("j", "enter")
            assert "+second" in str(body.content) and "+new" not in str(body.content)
            tabs.active = "page-report"
            md = app.query_one(Markdown)
            await until(lambda: md.source == "# Task report")
            assert files.option_count == 4
            files.focus()
            await pilot.press("down", "down", "enter")
            await until(lambda: md.source == "Review passed")
            await pilot.press("down", "enter")
            await until(lambda: md.source == "Handoff text")
            tabs.active = "page-events"
            table = app.query_one("#events", DataTable)
            await until(lambda: table.row_count == 4)
            await pilot.press("t")
            choices = app.screen.query_one(SelectionList)
            choices.deselect_all().select("check")
            await pilot.click("#confirm")
            assert table.row_count == 1 and table.get_row_at(0)[0] == "3"
            table.focus()
            await pilot.press("enter")
            assert '"duration_s": 4' in str(app.screen.query_one(Static).content)
            await pilot.press("escape", "1", "g")
            chart = app.query_one("#gantt", OptionList)
            await until(lambda: chart.option_count >= 4 and chart.highlighted_option is not None)
            assert app.view.mode == "gantt" and chart.display
            # Project-level view tabs follow `g`; the gantt is full width (list collapsed), `b` toggles it.
            modes, left = app.query_one("#modes", Tabs), app.query_one("#left")
            assert modes.active == "mode-gantt" and not left.display
            await pilot.press("b")
            assert left.display and app.view.sidebar_gantt
            await pilot.press("b")
            assert not left.display and not app.view.sidebar_gantt
            chart.focus()
            await pilot.press("plus", "right", "home", "minus", "down", "enter")
            assert app.view.mode == "tasks" and app.view.selected == "Z" and tabs.active == "page-overview"
            assert modes.active == "mode-tasks" and left.display  # task list kept beside the pages
            modes.active = "mode-gantt"  # clicking the tab is the same as `g`
            await until(lambda: app.view.mode == "gantt")
            modes.active = "mode-tasks"
            await until(lambda: app.view.mode == "tasks")
            await until(lambda: "Other project" in str(app.query_one("#overview", Static).content))
            await pilot.press("g", "b")
        restored = OrchApp(config).view
        assert restored.mode == "gantt" and restored.sidebar_gantt and restored.sidebar_tasks

    asyncio.run(exercise())


def test_server_live_log_and_task_row(config: Config, live_server: data.ServerBackend,
                                      monkeypatch: pytest.MonkeyPatch) -> None:
    from textual.widgets import DataTable, Static, Tabs
    from orch.tui.app import OrchApp

    record = live_server.store.create(parse_task(spec(config, "A", "Streaming")), "quick")

    async def exercise() -> None:
        app = OrchApp(config)
        async with app.run_test(size=(120, 32)):
            await until(lambda: app.live and app.details is not None)
            app.query_one("#pages", Tabs).active = "page-log"
            await until(lambda: not app.live_refresh_pending and app.loading_detail is None)
            record.update(round=2, state="coding")
            record.events.append("agent_event", round=2, kind="command", cmd="live command", exit=0)
            body = app.query_one("#page-text", Static)
            await until(lambda: "live command" in str(body.content))
            row = app.query_one("#tasks", DataTable).get_row("A")
            assert list(map(str, row[2:5])) == ["A", "coding", "r2"]
            assert str(body.content).count("live command") == 1
            assert "live" in str(app.query_one("#header", Static).content)
            remove_state(config.server.data_dir)
            app.refresh_data()
            await until(lambda: type(app.backend) is data.LocalBackend)
            assert not app.live
            write_state(config.server.data_dir, live_server.state)
            app.refresh_data()
            await until(lambda: app.live and not app.live_refresh_pending)
            backend = app.backend
            assert isinstance(backend, data.ServerBackend)
            header = app.query_one("#header", Static)
            assert "server ● live · scheduler off" in str(header.content)
            schedule_refresh = Mock()
            monkeypatch.setattr(app, "_schedule_live_rows", schedule_refresh)
            app._frame(backend, "tick", {"tick_count": 1, "schedule_interval": 1,
                                         "last_tick": datetime.now(timezone.utc).isoformat(),
                                         "last_tick_duration_s": 0.01, "last_tick_error": None})
            assert app.last_tick_seen is not None and app.server_info is not None
            assert app.server_info["tick_count"] == 1
            assert "server ● live · tick 0s ago" in str(header.content)
            assert any(span.style == "bold green" for span in header.content.spans)
            assert not app.rows_dirty
            schedule_refresh.assert_not_called()

            app.view.animation = False
            app.server_info["last_tick"] = (datetime.now(timezone.utc) - timedelta(seconds=12)).isoformat()
            await until(lambda: "server ● live · stalled" in str(header.content))
            assert any(span.style == "bold red" for span in header.content.spans)
            schedule_refresh.assert_not_called()

            previous_seen = app.last_tick_seen
            snapshot = dict(app.server_info, tick_count=2, last_tick=datetime.now(timezone.utc).isoformat())
            monkeypatch.setattr(data.ServerBackend, "server", lambda self: snapshot)
            app.refresh_data()
            await until(lambda: app.server_info is not None and app.server_info["tick_count"] == 2)
            assert app.last_tick_seen is not None and app.last_tick_seen > previous_seen
            assert any(span.style == "dim green" for span in header.content.spans)
            await header.remove()
            app._header_status()

    asyncio.run(exercise())


def test_agents_view_and_session_overview(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from textual.widgets import DataTable, Input, Label, Static, Tab, Tabs
    from orch.tui.app import OrchApp
    from orch.tui.dialogs import HelpDialog

    config.limits.max_parallel_workers = 2
    config.projects["demo"].max_parallel_tasks = 1
    store = TaskStore(config.server.data_dir)
    rows: list[data.Row] = []
    monkeypatch.setattr(data.LocalBackend, "list_agents", lambda self: rows.copy())
    monkeypatch.setattr(api, "driver_alive", lambda record: any(row["task"] == record.id for row in rows))
    abort = Mock(return_value=ops.Aborted("A", "coding", True))
    monkeypatch.setattr(ops, "abort", abort)
    activity = "Compile the project " + "with a long argument " * 5 + "and show the final result"

    async def exercise() -> None:
        app = OrchApp(config)
        async with app.run_test(size=(120, 38)) as pilot:
            overview = app.query_one("#overview", Static)
            detail = app.query_one("#agent-detail", Static)
            table = app.query_one("#agents", DataTable)
            badge = app.query_one("#mode-agents", Tab)
            pages = app.query_one("#pages", Tabs)
            left = app.query_one("#left")
            keys = str(app.query_one("#keys", Static).content)
            await pilot.click("#keys", offset=(1 + keys.index("w agents"), 0))
            assert app.view.mode == "agents" and not left.display
            await pilot.click("#keys", offset=(1 + keys.index("? help"), 0))
            assert isinstance(app.screen, HelpDialog)
            await pilot.press("escape")
            table.focus()
            assert str(badge.label) == "Agents 0/2"
            assert "No agents running · slots 0/2 · waiting 0" in str(detail.content)

            record = store.create(parse_task(spec(config, "A", "Running task")), "quick")
            record.update(state="coding", round=4)
            for number in range(1, 4):
                record.events.append("agent_turn", round=number, session="session1-original", profile="quick")
            record.events.append("state", round=3, restart=True)
            record.events.append("agent_turn", round=4, session="session2-restarted", profile="deep")
            record.events.append("agent_event", round=4, kind="command", cmd=activity)
            rows.append({"task": "A", "state": "coding", "project": "demo", "round": 4, "model": "gpt-model",
                         "effort": "high", "session": "session2-restarted", "elapsed_s": 500, "tokens_cycle": 150,
                         "budget": 100, "children": [{"pid": 4120, "name": "codex.exe", "rss_mb": 63.5}],
                         "worker": {"pid": 4120, "role": "worker", "elapsed_s": 65, "rss_mb": 63.5,
                                    "tree": [{"pid": 4188, "ppid": 4120, "name": "node", "rss_mb": 4},
                                             {"pid": 5090, "ppid": 4188, "name": "rg", "rss_mb": 2}]},
                         "last_activity": {"ts": None, "type": "agent_event", "kind": "command", "summary": activity}})
            app.refresh_data()
            await until(lambda: table.row_count == 1)
            assert str(badge.label) == "Agents 1/2" and table.has_focus
            await check_selection(pilot, table, "green")
            assert "slots 1/2 · demo 1/1 (full) · waiting 0" in str(app.query_one("#agent-slots", Static).content)
            row = table.get_row("A")
            assert list(map(str, row[2:-1])) == [
                "A", "demo", "coding", "r4", "gpt-model / high", "session2", "1m05s", "150/100", "—", "—", "63.5 MB"]
            assert row[9].spans[0].style == "red"
            rows[0]["budget"] = None
            app.refresh_data()
            await until(lambda: str(table.get_row("A")[9]) == "150")
            assert not table.get_row("A")[9].spans
            assert str(row[-1]).startswith("Compile the project") and str(row[-1]).endswith("…")
            for value in (activity, "session2-restarted", "codex.exe 4120", "└─ node 4188", "   └─ rg 5090"):
                assert value in str(detail.content)
            rows[0]["turns"] = [{"round": 3, "tokens": 40100, "duration_s": 362.0, "ok": True},
                                {"round": 4, "tokens": 12300, "duration_s": 130.0, "ok": False}]
            app.refresh_data()
            await until(lambda: "Tokens/turn" in str(detail.content))
            assert [str(column.label) for column in table.columns.values()][9:12] == ["Tokens", "Tok/turn", "Time/turn"]
            for cell in table.get_row("A")[10:12]:
                assert str(cell) == "      █▃"
                assert [(span.start, span.end, span.style) for span in cell.spans] == [(7, 8, "red")]
            assert "last 12.3k · max 40.1k · total 52.4k · 2 turns" in str(detail.content)
            assert "Time/turn" in str(detail.content) and "last 2m 10s · max 6m 02s" in str(detail.content)
            store.create(parse_task(spec(config, "C", "Queued task")), "quick").transition(State.QUEUED)
            app.refresh_data()
            await until(lambda: "C · project limit" in str(detail.content))
            config.limits.max_parallel_workers = 1
            app.refresh_data()
            await until(lambda: "C · global limit" in str(detail.content))
            reset = datetime.now().astimezone() + timedelta(hours=1)
            reason = f"worker quota until {reset:%H:%M}"
            block_worker(config.server.data_dir, "codex", reset, "rate limited", "A")
            rows[0]["quota_until"] = reset.isoformat()
            app.refresh_data()
            await until(lambda: f"C · {reason}" in str(detail.content))
            assert str(table.get_row("A")[4]) == reason
            assert str(table.get_cell("A", "light")) == "⧗"
            assert clear_worker(config.server.data_dir, "codex")
            del rows[0]["quota_until"]
            config.limits.max_parallel_workers = 2

            app.query_one("#filter", Input).value = "hidden by filter"
            await pilot.press("enter")
            assert app.view.mode == "tasks" and app.view.selected == "A" and pages.active == "page-overview"
            await until(lambda: "session2 · r4 · deep · restarted" in str(overview.content))
            for value in ("Sessions", "session1 · r1–r3 · quick", "Context was not carried over between these sessions"):
                assert value in str(overview.content)
            assert await pilot.click("#mode-agents")
            await until(lambda: app.view.mode == "agents")
            bar = str(app.query_one("#actions", Static).content)
            assert "Enter overview   l log" in bar
            await pilot.click("#actions", offset=(1 + bar.index("Enter overview"), 0))
            assert app.view.mode == "tasks" and app.view.selected == "A" and pages.active == "page-overview"
            await pilot.press("w", "l")
            assert app.view.mode == "tasks" and app.view.selected == "A" and pages.active == "page-log"
            await until(lambda: activity in str(app.query_one("#page-text", Static).content))

            await pilot.press("w", "x")
            assert "Abort · A" in str(app.screen.query_one(Label).content)
            abort.assert_not_called()
            await pilot.press("escape", "x")
            await pilot.click("#confirm")
            await until(lambda: abort.called)
            abort.assert_called_once_with(config, app.store, "A", by="tui")
            await pilot.press("b")
            assert left.display and app.view.sidebar_agents

            waiting_spec = parse_task(spec(config, "B", "Blocked task", "other"))
            waiting_spec.source = None
            waiting_spec.depends_on = ["dependency"]
            store.create(waiting_spec, "quick").transition(State.QUEUED)
            await pilot.press("3")
            assert app.project == "other" and app.view.mode == "tasks"
            await pilot.press("w")
            app.refresh_data()
            await until(lambda: "B · dependencies dependency" in str(detail.content))
            assert "No agents running · slots 1/2 · waiting 1" in str(detail.content) and not left.display
            await pilot.press("1")
            assert app.view.mode == "agents" and left.display and table.row_count == 1
        restored = OrchApp(config)
        assert restored.view.mode == "agents" and restored.view.sidebar_agents
        assert restored.views["other"].mode == "agents" and not restored.views["other"].sidebar_agents

    asyncio.run(exercise())


def test_old_gantt_preferences_open_chart(config: Config) -> None:
    from textual.widgets import Tabs
    from orch.tui.app import OrchApp

    path = config.server.data_dir / "tui-state.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"project": "demo", "views": {"demo": {"gantt": True, "sidebar_gantt": True}}}),
                    encoding="utf-8-sig")

    async def exercise() -> None:
        app = OrchApp(config)
        async with app.run_test(size=(120, 32)):
            assert app.view.mode == "gantt" and app.query_one("#gantt").display and app.query_one("#left").display
            assert app.query_one("#modes", Tabs).active == "mode-gantt"
        saved = json.loads(path.read_text(encoding="utf-8"))["views"]["demo"]
        assert saved["mode"] == "gantt" and "gantt" not in saved

    asyncio.run(exercise())


@pytest.mark.parametrize("width", [80, 50])
def test_narrow_layout(config: Config, width: int) -> None:
    from textual.widgets import Static
    from orch.tui.app import OrchApp

    config.tui.glyphs = "ascii"
    store = TaskStore(config.server.data_dir)
    for name in ("A", "B"):
        store.create(parse_task(spec(config, name, "Task " + name)), "quick")

    async def exercise() -> None:
        app = OrchApp(config)
        async with app.run_test(size=(width, 30 if width == 80 else 20)) as pilot:
            await until(lambda: app.details is not None)
            first = app.view.selected
            assert str(app.table.get_cell(first, "bar")) == ">"
            assert str(app.table.get_cell(first, "light")) == "o"
            assert not app.query_one("#projects").display and not app.query_one("#left").display
            assert app.query_one("#overview").display and app.query_one("#actions").display
            assert app.query_one("#right").size.width == width
            await pilot.press("]")
            assert app.view.selected != first
            assert str(app.table.get_cell(first, "bar")) == " "
            assert str(app.table.get_cell(app.view.selected, "bar")) == ">"
            await pilot.press("[")
            assert app.view.selected == first
            if width == 80:
                assert first in str(app.query_one("#selector", Static).content)
                await pilot.press("tab")
                assert app.query_one("#left").display and app.query_one("#tasks").has_focus
                await pilot.press("tab", "p")
                assert not app.query_one("#left").display and app.project == "demo"
            else:
                await pilot.press("g", "tab")
                assert all(not app.query_one(s).display for s in ("#header", "#pages", "#gantt", "#selector", "#keys"))
    asyncio.run(exercise())


def test_log_scroll_and_event_cursor(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from textual.containers import VerticalScroll
    from textual.widgets import Static, Tabs
    from orch.tui.app import OrchApp

    store = TaskStore(config.server.data_dir)
    record = store.create(parse_task(spec(config, "A", "Long log")), "quick")
    for i in range(50):
        record.events.append("agent_event", kind="command", cmd=f"command {i}")
    cursors: list[int] = []
    fetch = data.LocalBackend.task_events

    def read(self: data.LocalBackend, task_id: str, after: int = 0, types: set[str] | None = None) -> data.Row:
        cursors.append(after)
        return fetch(self, task_id, after, types)

    monkeypatch.setattr(data.LocalBackend, "task_events", read)

    async def exercise() -> None:
        app = OrchApp(config)
        async with app.run_test(size=(110, 24)) as pilot:
            await until(lambda: app.details is not None)
            app.query_one("#pages", Tabs).active = "page-log"
            scroll = app.query_one("#page-scroll", VerticalScroll)
            body = app.query_one("#page-text", Static)
            await until(lambda: scroll.max_scroll_y > 10 and "command 49" in str(body.content))
            for follow in (False, True):
                scroll.scroll_to(y=scroll.max_scroll_y if follow else 5, animate=False, immediate=True)
                command = f"follow={follow}"
                record.events.append("agent_event", kind="command", cmd=command)
                app.refresh_data()
                await until(lambda cmd=command: cmd in str(body.content))
                # Following happens on the next layout refresh; under full-suite load one
                # pause is not always enough, so wait for it (bounded by `until`'s timeout).
                if follow:
                    await until(lambda: scroll.scroll_y == scroll.max_scroll_y)
                else:
                    await pilot.pause()
                    assert scroll.scroll_y == 5
            assert cursors[0] == 0 and all(c >= 51 for c in cursors[1:]) and 52 in cursors

    asyncio.run(exercise())


def test_display_command_unwraps_powershell_launcher() -> None:
    # Shape recorded by Codex on Windows (real data).
    raw = r'"C:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -Command "rg -n \"raise\\(|x\" src"'
    assert display_command(raw) == r'rg -n "raise\(|x" src'
    single = r"""C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe -Command 'git status --short'"""
    assert display_command(single) == "git status --short"
    assert display_command("pytest -q") == "pytest -q"


def test_human_duration() -> None:
    assert [human_duration(s) for s in (None, 0, 7.48, 65, 1990.95, 3725, 52729, 200000)] == [
        "", "0s", "7s", "1m05s", "33m", "1h02m", "14h38m", "2d07h"]


def test_timeline_scale_ignores_idle_time() -> None:
    # Real data: a night waiting for approval squashed a 33-minute coding bar to two blocks.
    def state(ts: str, src: str, dst: str, day: int = 23) -> dict:
        return {"type": "state", "ts": f"2026-11-{day}T{ts}+08:00", "from": src, "to": dst, "round": 1}

    rows = timeline_rows([
        state("17:00:00", "queued", "preparing"), state("17:00:10", "preparing", "coding"),
        state("17:33:10", "coding", "awaiting_review"), state("17:35:00", "awaiting_review", "review_passed"),
        state("17:35:00", "review_passed", "awaiting_human"), state("09:04:57", "awaiting_human", "merged", 24),
    ], 40)
    coding = next(r for r in rows if r.label.endswith("→ coding"))
    waiting = next(r for r in rows if r.label.endswith("→ awaiting_human"))
    assert coding.blocks >= 35 and not coding.waiting
    assert waiting.waiting and waiting.style == "dim"
    assert waiting.blocks == 40 and waiting.capped


def test_autopilot_panel_and_acceptance(config: Config, live_server: data.ServerBackend,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    from textual.widgets import Button, Checkbox, DataTable, Input, Static
    from orch import autopilot, integration
    from orch.events import EventLog
    from orch.tui.app import OrchApp

    settings = config.project("demo")
    settings.plan_path.parent.mkdir(parents=True, exist_ok=True)
    settings.plan_path.write_text("project: demo\nmilestones:\n- {id: M1, title: Release}\n"
                                  "- {id: M2, title: Next}\ntasks:\n- {id: T1, milestone: M1}\n", encoding="utf-8")
    broken_plan = config.project("other").plan_path
    broken_plan.write_text("project: [", encoding="utf-8")
    entry = integration.IntegrationBranch("demo", "M1", "dev/m1", "main", "a" * 40,
                                          str(settings.worktree_root), "2026-12-15T00:00:00+00:00", "cli")
    with integration._registry(config, settings) as (registry, branches):
        branches[entry.branch] = entry
        integration._save(registry, branches)
    preview = Mock(return_value=dict(project="demo", milestone="M1", branch=entry.branch, base_branch="main",
                                     state="active", tasks=[], commits=[dict(sha="b" * 40, subject="release work")],
                                     truncated=False, files_changed=0, diffstat="", ready=False, blocking=[],
                                     incomplete=["T1"]))
    monkeypatch.setattr(integration, "acceptance", preview)
    directory = config.server.data_dir / "autopilot/demo/m1"
    directory.mkdir(parents=True)
    run = dict(project="demo", milestone="M1", branch=entry.branch, status="stopped", current_task="T1",
               parked={"A": "audit_violation", "B": "dependency_change"},
               stop_reason="budget:worker_token_budget", usage={"worker_tokens": 1_200_000},
               budgets={"worker_token_budget": 3_000_000, "max_tasks": 1}, counters={"tasks_merged": 0})
    path = directory / "state.json"
    path.write_text(json.dumps(run), encoding="utf-8")
    EventLog(directory / "events.jsonl", "M1").append("autopilot", step="stopped", reason=run["stop_reason"])
    accept = Mock(return_value={"merge_commit": "abcd", "merge_dir": str(settings.repo),
                                "deleted_branches": ["orch/T1"], "warnings": ["kept dev/m1"]})
    monkeypatch.setattr(integration, "accept", accept)
    launch = Mock(return_value=(directory, Mock(pid=7)))
    monkeypatch.setattr(autopilot, "launch_background", launch)

    def save_config(limit: int, data_dir: str = "data") -> None:
        config.path.write_text(json.dumps({
            "version": 1, "server": {"data_dir": data_dir}, "codex": {"wrapper": "codex"},
            "profiles": {"quick": {"model": "model", "effort": "high"}},
            "autopilot": {"max_tasks": limit},
            "projects": {name: {"repo": str(p.repo), "base_branch": "main", "worktree_root": str(p.worktree_root)}
                         for name, p in config.projects.items()},
        }), encoding="utf-8")

    writes = []
    request = data.ServerBackend._request

    def read_only(backend: data.ServerBackend, route: str, body: data.Row | None = None) -> object:
        if body is not None:
            writes.append(route)
        return request(backend, route, body)

    monkeypatch.setattr(data.ServerBackend, "_request", read_only)

    async def exercise() -> None:
        app = OrchApp(config)
        async with app.run_test(size=(140, 42)) as pilot:
            await pilot.pause()
            await pilot.press("u")
            await pilot.pause()
            table = app.query_one("#autopilot-runs", DataTable)
            await until(lambda: table.row_count == 3)
            await check_selection(pilot, table, "yellow")
            _, signal, project, milestone, status, merged, _ = table.get_row_at(2)
            assert (str(signal), str(project), str(milestone), status, merged) == ("✕", "other", "", "error", "0/0")
            assert app.view.mode == "autopilot" and isinstance(app.backend, data.ServerBackend)
            detail = str(app.query_one("#run-detail", Static).content)
            assert "autopilot.worker_token_budget" in detail and "1200000 used, 3000000 allowed" in detail
            assert "[human only] orch autopilot resume demo --goal M1" in detail
            assert "orch autopilot start" not in detail
            assert all(s in detail for s in ("Release", entry.branch, "Current task: T1", "worker 1.2M / 3M",
                                             "▓▓▓▓░░░░░░", "budget:worker_token_budget", "planned"))
            bar = app.query_one("#actions", Static)
            assert "r Resume" in str(bar.content) and "a Accept" in str(bar.content) and "Stop" not in str(bar.content)
            config.path.write_text("version: [", encoding="utf-8")
            await pilot.press("r", "a")
            await pilot.pause()
            assert "orch.yaml" in str(app.query_one("#status", Static).content)
            assert app.screen is app.main_screen and app.config is config
            save_config(1, "different-data")
            await pilot.press("r", "a")
            await pilot.pause()
            assert "server.data_dir" in str(app.query_one("#status", Static).content)
            assert app.screen is app.main_screen and app.config is config
            assert not launch.called and not preview.called and not accept.called

            save_config(2)
            await pilot.press("a")
            await until(lambda: app.screen is not app.main_screen)
            preview.assert_called_once()
            assert preview.call_args.args[0].autopilot.max_tasks == 2
            assert preview.call_args.args[2:] == ("demo", entry.branch)
            preview_text = " ".join(str(widget.content) for widget in app.screen.query(Static))
            assert "Parked: A (audit_violation)" in preview_text and "Parked: B (dependency_change)" in preview_text
            await pilot.pause()
            button = app.screen.query_one("#confirm", Button)
            app.screen.query_one(Input).value = "m1"
            check = app.screen.query_one("#partial", Checkbox)
            check.value = True
            await pilot.pause()
            assert button.disabled
            check.value = False
            app.screen.query_one(Input).value = "M1"
            await pilot.pause()
            assert button.disabled
            check.value = True
            await pilot.pause()
            assert not button.disabled
            save_config(3)
            await pilot.click("#confirm")
            await pilot.pause()
            await until(lambda: accept.called and not app.writing)
            accept.assert_called_once_with(app.config, app.store, "demo", entry.branch, by="tui", partial=True)
            assert app.config.autopilot.max_tasks == 3 and app.backend.config is app.config
            message = str(app.query_one("#status", Static).content)
            assert all(text in message for text in ("abcd", "orch/T1", "kept dev/m1")) and not writes

            save_config(4)
            table.focus()
            await pilot.press("r")
            budgets = " ".join(str(widget.content) for widget in app.screen.query(Static))
            assert "max_tasks=4 (was 1)" in budgets and "worker_token_budget=3000000" in budgets
            app.screen.query_one(Input).value = "M1"
            await pilot.pause()
            await pilot.click("#confirm")
            await until(lambda: launch.called and not app.writing)
            launch.assert_called_once_with(app.config, "demo", "M1", resume=True)
            assert app.config.autopilot.max_tasks == 4
            launch.reset_mock()
            save_config(5)

            table.focus()
            await pilot.press("down")
            assert "r Start" in str(bar.content) and "Accept" not in str(bar.content)
            await pilot.press("r")
            assert app.screen.query_one("#confirm", Button).disabled
            app.screen.query_one(Input).value = "M2"
            await pilot.pause()
            await pilot.click("#confirm")
            await pilot.pause()
            await until(lambda: launch.called and not app.writing)
            launch.assert_called_once_with(app.config, "demo", "M2", resume=False)
            assert app.config.autopilot.max_tasks == 5 and app.backend.config is app.config

            run.update(status="running", pid=os.getpid(), pid_created=autopilot.process_created(os.getpid()))
            path.write_text(json.dumps(run), encoding="utf-8")
            settings.plan_path.write_text("project: [", encoding="utf-8")
            app.refresh_data()
            await until(lambda: app.runs[0]["status"] == "running" and table.row_count == 2)
            table.focus()
            table.move_cursor(row=1)
            await pilot.pause()
            assert str(broken_plan) in str(app.query_one("#run-detail", Static).content)
            assert app.run_panel.actions() == {}
            await pilot.press("r", "a", "s")
            assert app.screen is app.main_screen and not app.writing

            broken_plan.write_text("project: {", encoding="utf-8")
            error = app.run_panel.selected["error"]
            app.refresh_data()
            await until(lambda: app.runs[-1]["error"] != error)
            assert app.run_panel.selected["milestone"] == ""
            await pilot.press("up")
            await pilot.pause()
            assert str(bar.content) == "s Stop"
            detail = str(app.query_one("#run-detail", Static).content)
            assert "autopilot.worker_token_budget" not in detail
            assert "Parked: A (audit_violation)" in detail and "Parked: B (dependency_change)" in detail
            assert "orch review A --pass" in detail and "orch approve B --dependencies" in detail
            assert "orch autopilot resume demo --goal M1" in detail
            assert f"Warning: {settings.plan_path}" in str(app.query_one("#run-detail", Static).content)
            stop = Mock(return_value=directory)
            monkeypatch.setattr(autopilot, "stop", stop)
            await pilot.press("s")
            await pilot.pause()
            stop.assert_called_once_with(app.config, "demo", milestone="M1")
            assert not writes

            await pilot.press("3")
            await pilot.pause()
            assert app.project == "other" and table.row_count == 1
            await pilot.press("1")
            await pilot.pause()
            assert app.project == "" and table.row_count == 2
        assert load_views(app.state_path)[1][""].mode == "autopilot"

    asyncio.run(exercise())


def test_acceptance_task_notes(config: Config) -> None:
    from textual.widgets import DataTable, Static
    from orch.tui.app import OrchApp
    from orch.tui.autopilot import MilestoneDialog, NotesDialog

    store = TaskStore(config.server.data_dir)
    record = store.create(parse_task(spec(config, "T1", "First task")), "quick")
    (record.dir / "planner_notes.md").write_text("Reviewed by planner", encoding="utf-8-sig")
    (record.dir / "report.md").write_text("Verification passed", encoding="utf-8")
    run = dict(project="demo", milestone="M1", branch="dev/m1", status="completed")
    view = dict(run, base_branch="main", state="active", commits=[], truncated=False, diffstat="",
                files_changed=0, ready=True, blocking=[], incomplete=[],
                open_issue_count=1, open_issues=[dict(id="T1#1", text="Check [parser]", delivery="goes to T2")],
                tasks=[dict(task=record.id, title="First task", last_review_verdict="pass", review_rounds=1,
                            verified=False, method="manual", by="planner", tokens_billable=10,
                            commit="abc", merge_commit="def")], warning="Warning: unchecked tip")

    async def exercise() -> None:
        app = OrchApp(config, store)
        async with app.run_test(size=(120, 40)) as pilot:
            await app.push_screen(MilestoneDialog(run, store, view))
            assert not list(app.screen.query("#partial"))
            table = app.screen.query_one("#accepted-tasks", DataTable)
            assert table.row_count == 1
            assert [str(cell) for cell in table.get_row(record.id)[-2:]] == ["manual", "planner"]
            assert any("unchecked tip" in str(w.content) for w in app.screen.query(Static))
            assert any("Open issues: 1" in str(w.content) and "T1#1 (goes to T2)" in str(w.content)
                       and "Check [parser]" in str(w.content) for w in app.screen.query(Static))
            table.focus()
            await pilot.press("enter")
            assert isinstance(app.screen, NotesDialog)
            text = " ".join(str(widget.content) for widget in app.screen.query(Static))
            assert "Reviewed by planner" in text and "Verification passed" in text
            await pilot.press("escape")
            assert isinstance(app.screen, MilestoneDialog)

    asyncio.run(exercise())


def test_home_settings_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("ruamel.yaml")
    from orch import onboarding
    from orch.doctor import DoctorReport
    from orch.tui.app import OrchApp
    from orch.tui.dialogs import ConfigDiffDialog
    from orch.tui.settings import SettingsView

    monkeypatch.setenv("ORCH_HOME", str(tmp_path))
    path = tmp_path / "orch.yaml"
    path.write_text("""version: 1
codex: {wrapper: codex}
profiles: {default: {}}
projects:
  demo:
    repo: demo
    worktree_root: wt
    base_branch: main
    planning_dir: projects/demo
    build: {cmd: original}
  cpp-app:
    repo: cpp-app
    worktree_root: wt
    base_branch: main
    planning_dir: projects/cpp-app
    build: {cmd: unrelated}
""", encoding="utf-8")
    config = load_config(path)
    project = config.project("demo")
    onboarding.record_approval(config, project)
    path.write_text(path.read_text(encoding="utf-8").replace("original", "manual"), encoding="utf-8")
    doctor = Mock(return_value=DoctorReport("demo", "", "", "", None, [], {}, []))
    monkeypatch.setattr("orch.tui.settings.run_doctor", doctor)

    async def exercise() -> None:
        app = OrchApp(load_config(path), project="demo")
        async with app.run_test(size=(120, 44)) as pilot:
            await pilot.press("comma")
            await pilot.pause()
            panel = app.screen.query_one(SettingsView)
            assert panel.doc
            panel.doc.set(("projects", "demo", "build", "timeout_min"), 30)
            panel.review()
            await pilot.pause()
            assert isinstance(app.screen, ConfigDiffDialog)
            assert all(term in app.screen.diff for term in ("original", "manual", "outside the sandbox"))
            assert "unrelated" not in app.screen.diff
            await pilot.click("#confirm")
            await pilot.pause()
            saved = load_config(path)
            onboarding.require_approved(saved, saved.project("demo"))
            assert not (saved.project("cpp-app").planning_dir / "approved.json").exists()
            assert panel.restart_dir is None
            monkeypatch.setattr("orch.tui.settings.read_state", lambda directory: Mock())
            pending = project.planning_dir / "proposal.yaml"
            pending.write_text("checks: [{name: types, cmd: demo, source: 'guess: README'}]", encoding="utf-8")
            await pilot.click("#settings-setup")
            await pilot.pause()
            assert isinstance(app.screen, ConfigDiffDialog) and "GUESS" in app.screen.diff
            await pilot.click("#confirm")
            for _ in range(30):
                await pilot.pause(0.1)
                if doctor.called:
                    break
            assert doctor.call_args.kwargs["build"] and not pending.exists()
            assert panel.restart_dir == panel.server_dir
            assert load_config(path).project("demo").checks == [CheckSpec("types", "demo")]

    asyncio.run(exercise())
