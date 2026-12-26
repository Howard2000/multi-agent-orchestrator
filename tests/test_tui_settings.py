"""Local YAML editing, file boundaries and Settings interactions."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
import subprocess
from threading import Event
from unittest.mock import Mock, patch

import pytest

pytest.importorskip("ruamel.yaml")
pytest.importorskip("textual")

from textual.pilot import Pilot
from textual.widgets import Button, DataTable, Input, OptionList, Select, Static, Switch, TextArea

from orch import cli
from orch.config import Config, ConfigError, load_config
from orch.doctor import Check, DoctorReport
from orch.tui import settings
from orch.tui.view import overview
from orch.tui.app import OrchApp
from orch.tui.config_doc import ConfigDoc, commit, git_status

SOURCE = """# 项目 · editorial spacing and quotes
version: 1

server: { data_dir: data }
codex:
  wrapper: 'codex'
  common_args: [ --json, "--local" ] # leave spacing alone
profiles:
  default:   { model: 'worker', effort: high } # 默认
  quick: { model: fast, effort: low }
routing:
  escalate: { ladder: [default, quick] }
limits:
  max_parallel_workers: 2    # 并发
projects:
  sample:
    repo: .
    base_branch: main
    worktree_root: ../trees
    build:
      cmd: >-
        build --target
        "a long target"
    tests:
      - name: smoke
        cmd: "run smoke"
"""


@pytest.fixture
def path(tmp_path: Path) -> Path:
    target = tmp_path / "orch.yaml"
    target.write_bytes(SOURCE.encode("utf-8"))
    return target


def test_config_doc_retries_permission_errors(path: Path) -> None:
    raw = ("\ufeff" + SOURCE.replace("\n", "\r\n")).encode("utf-8")
    path.write_bytes(raw)
    with patch.object(Path, "read_bytes", side_effect=[PermissionError(), raw, PermissionError(), raw]):
        doc = ConfigDoc.load(path)
        assert doc.render().encode("utf-8") == raw
        assert not doc.changed_on_disk()


@pytest.mark.parametrize("newline", ["\r\n", "\n"])
@pytest.mark.parametrize("bom", ["\ufeff", ""])
def test_round_trip_and_surgical_edits(path: Path, newline: str, bom: str) -> None:
    original = bom + SOURCE.replace("\n", newline)
    path.write_bytes(original.encode("utf-8"))
    doc = ConfigDoc.load(path)
    assert doc.render().encode("utf-8") == path.read_bytes()
    key = ("limits", "max_parallel_workers")
    doc.set(key, 3)
    assert doc.render() == original.replace("workers: 2", "workers: 3")
    assert [line for line in doc.diff(doc.render()).splitlines() if line[:2] in ("- ", "+ ")] == [
        "-  max_parallel_workers: 2    # 并发", "+  max_parallel_workers: 3    # 并发"]
    doc.set(("profiles", "default", "model"), "new model")
    assert doc.render() == original.replace("workers: 2", "workers: 3").replace("'worker'", "'new model'")
    doc.set(("codex", "common_args"), ["--json", "--changed"])
    assert '[ --json, "--changed" ]' in doc.render()
    doc.set(key, 2)
    assert doc.get(key) == 2
    assert not doc.validate(doc.render())


def test_defaults_lists_and_loader(path: Path) -> None:
    doc = ConfigDoc.load(path)
    project = ("projects", "sample")
    doc.set((*project, "artifact_paths"), ["a", "b"], [])
    assert doc.validate(doc.render()) == []
    assert "artifact_paths:" in doc.render()
    doc.set((*project, "artifact_paths"), [], [])
    assert doc.render() == SOURCE
    doc.set(("limits", "unavailable_retries"), 0)
    doc.set(("limits", "unavailable_retries"), 2)
    assert doc.render() == SOURCE
    doc.set(("limits", "max_parallel_workers"), 0)
    assert "positive integer" in doc.validate(doc.render())[0]
    doc.set(("limits", "max_parallel_workers"), 2)
    doc.set(("routing", "default"), "missing")
    assert "unknown profile" in doc.validate(doc.render())[0]
    with pytest.raises(ConfigError, match="unknown profile"):
        doc.save(doc.render(), backup_dir=path.parent / "backups")
    assert list(path.parent.iterdir()) == [path]


def test_save_conflict_backup_rotation_and_cleanup(path: Path) -> None:
    backups = path.parent / "backups"
    doc = ConfigDoc.load(path)
    for i in range(22):
        before = path.read_bytes()
        doc.set(("limits", "max_parallel_workers"), i + 3)
        doc.save(doc.render(), backup_dir=backups)
        assert max(backups.iterdir()).read_bytes() == before
    assert len(list(backups.iterdir())) == 20
    assert set(path.parent.iterdir()) == {path, backups}
    path.write_bytes(b"# external\n" + before)
    with pytest.raises(ConfigError, match="changed on disk"):
        doc.save(doc.render(), backup_dir=backups)
    assert path.read_bytes().startswith(b"# external")


def test_git_commits_only_config(path: Path) -> None:
    repo = path.parent

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True,
                              encoding="utf-8").stdout.strip()

    git("init")
    git("config", "user.email", "test@localhost")
    git("config", "user.name", "Test")
    other = repo / "other"
    other.write_bytes(b"original")
    git("add", "--", "orch.yaml", "other")
    git("commit", "-m", "initial")
    assert git_status(path) == {"repo": repo, "dirty": False}
    other.write_bytes(b"staged separately")
    git("add", "other")
    path.write_bytes(path.read_bytes() + b"# edited\n")
    assert git_status(path)["dirty"]
    commit(path, "save config")
    assert git("diff", "--cached", "--name-only") == "other"
    assert git("diff", "--name-only", "HEAD^", "HEAD") == "orch.yaml"
    assert not git_status(path)["dirty"]


async def until(predicate: Callable[[], object]) -> None:
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(0.025)


async def click(app: OrchApp, pilot: Pilot, selector: str) -> None:
    # Textual ignores a click while the animation of the previous one is still active.
    await until(lambda: any(not button.disabled and not button.has_class("-active")
                            for button in app.screen.query(selector).results(Button)))
    assert await pilot.click(selector)


async def switch(app: OrchApp, pilot: Pilot, action: Awaitable[object]) -> None:
    """Await an action that opens or closes a dialog, then the resulting screen."""
    screen = app.screen
    await action
    await until(lambda: app.screen is not screen and (len(app.screen_stack) == 1 or app.screen.query("#confirm")))
    await pilot.pause()


def rows(app: OrchApp) -> int:
    return sum(table.row_count for table in app.query("#settings-table").results(DataTable))


async def section(app: OrchApp, pilot: Pilot, title: str) -> None:
    options = app.query_one("#settings-sections", OptionList)
    # The list belongs to the previous scope until its form has been rebuilt.
    await until(lambda: any(option.id == title for option in options.options))
    view = app.query_one(settings.SettingsView)
    form = app.query_one(settings.SettingsForm)
    changed, old = view.section != title, list(form.children)
    options.highlighted = options.get_option_index(title)
    options.focus()
    await pilot.press("enter")
    if changed:
        await until(lambda: view.section == title and form.children and form.children[0] not in old)
    await pilot.pause()


def test_task_limits_and_effort_settings(path: Path) -> None:
    path.write_text(SOURCE.replace("limits:\n", "limits:\n  token_budget_per_task: 400000\n"), encoding="utf-8")

    async def exercise() -> None:
        app = OrchApp(load_config(path))
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.press("comma")
            await section(app, pilot, "Limits")
            budget = app.query_one("#field-token-budget-per-task", Input)
            timeout = app.query_one("#field-task-timeout-min", Input)
            assert budget.value == "400000" and timeout.value == ""
            assert budget.placeholder == timeout.placeholder == "no limit"
            budget.value = ""
            timeout.value = "180"
            await pilot.pause()
            await section(app, pilot, "Profiles")
            app.query_one("#settings-table", DataTable).move_cursor(row=0)
            await switch(app, pilot, click(app, pilot, "#entry-edit"))
            effort = app.screen.query_one("#field-effort", Input)
            assert effort.suggester is not None
            assert await effort.suggester.get_suggestion("xh") == "xhigh"
            effort.value = "extra-high_2"
            await switch(app, pilot, click(app, pilot, "#confirm"))
            doc = app.query_one(settings.SettingsView).doc
            assert not doc.validate(doc.render())
            assert doc.get(("limits", "token_budget_per_task")) is None
            assert doc.get(("limits", "task_timeout_min")) == 180
            assert doc.get(("profiles", "default", "effort")) == "extra-high_2"

    asyncio.run(exercise())


def test_overview_task_budget(path: Path) -> None:
    config = load_config(path)
    task = {"id": "T1", "state": "awaiting_review"}
    meta = {"project": "sample", "title": "Demo", "tokens_billable": 123}
    detail = {"meta": meta, "events": [], "depends_on": []}
    assert "123 / no limit this cycle" in overview(config, task, detail, [])
    meta["token_budget_per_task"] = 400000
    assert "123 / 400000 this cycle" in overview(config, task, detail, [])


def test_settings_review_commit_and_scopes(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_config(path)
    stage = Mock()
    stop, start = Mock(return_value=0), Mock(return_value=0)
    monkeypatch.setattr(cli, "_stop_server", stop)
    monkeypatch.setattr(cli, "_start_server", start)
    monkeypatch.setattr(settings, "commit", stage)
    monkeypatch.setattr(settings, "git_status", lambda path: {"repo": path.parent, "dirty": True})
    monkeypatch.setattr(settings, "read_state", lambda directory: object())

    async def exercise() -> None:
        app = OrchApp(config)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("comma")
            assert app.view.mode == "settings" and str(app.query_one("#settings-scope", Static).content) == "Global"
            await section(app, pilot, "Limits")
            for control in app.query(settings.FieldControl):
                label = control.query_one(".field-label")
                value = control.query_one(Input)
                assert control.region.height == value.region.height == 1
                assert label.region.y == value.region.y
                assert not control.query_one(".field-note").display
            field = app.query_one("#field-max-parallel-workers", Input)
            note = field.parent.parent.query_one(".field-note", Static)
            field.value = "0"
            await pilot.pause()
            assert app.query_one("#settings-save", Button).disabled
            assert "positive integer" in str(app.query_one("#settings-validation", Static).content)
            assert "•" in str(field.parent.query_one(".field-label").content)
            assert note.display and str(note.content) == "max_parallel_workers requires an integer ≥ 1"
            field.value = "4"
            await pilot.pause()
            assert not note.display
            field.focus()
            assert not app.query_one("#settings-save", Button).disabled, str(app.query_one("#settings-validation", Static).content)
            await switch(app, pilot, pilot.press("ctrl+s"))
            assert "+  max_parallel_workers: 4" in str(app.screen.query_one("#settings-diff", Static).content)
            await switch(app, pilot, click(app, pilot, "#confirm"))
            assert load_config(path).limits.max_parallel_workers == 4
            hints = str(app.query_one("#settings-hints", Static).content)
            assert "press R" in hints and "press C" in hints
            content = app.query_one("#settings-hints", Static).content
            assert [span.style.meta for span in content.spans] == [
                {"@click": "app.settings_restart"}, {"@click": "app.settings_commit"},
            ]
            stage.assert_not_called()
            app.query_one("#settings-sections").focus()
            await pilot.press("R")
            await app.workers.wait_for_complete()
            stop.assert_called_once_with(config.server.data_dir, 10.0)
            restarted, host, port, _ = start.call_args.args
            assert (restarted.limits.max_parallel_workers, host, port) == (4, "127.0.0.1", 8765)
            await switch(app, pilot, pilot.press("C"))
            app.screen.query_one("#commit-message", Input).value = "reviewed settings"
            await switch(app, pilot, click(app, pilot, "#confirm"))
            stage.assert_called_once_with(path, "reviewed settings")

            app.query_one("#commit-after-save", Switch).value = True
            app.query_one("#field-max-parallel-workers", Input).value = "5"
            await pilot.pause()
            assert not app.query_one("#settings-save", Button).disabled, str(app.query_one("#settings-validation", Static).content)
            await switch(app, pilot, pilot.press("ctrl+s"))
            await switch(app, pilot, click(app, pilot, "#confirm"))
            stage.assert_called_with(path, "orch settings: limits.max_parallel_workers")
            await section(app, pilot, "Profiles")
            app.query_one("#settings-table", DataTable).move_cursor(row=1)
            await pilot.click("#entry-remove")
            assert "ladder" in str(app.query_one("#settings-message", Static).content)
            await pilot.press("2")
            assert str(app.query_one("#settings-scope", Static).content) == "Project sample"
            await section(app, pilot, "Sandbox & validation")
            sandbox = app.query_one("#field-sandbox", Select)
            sandbox.value = "danger-full-access"
            await pilot.pause()
            warning = sandbox.parent.parent.query_one(".field-note", Static)
            assert warning.display and "unrestricted" in str(warning.content)
            await pilot.press("ctrl+z")
            await pilot.click("#settings-global")
            assert app.project == "" and app.view.mode == "settings"
        assert OrchApp(config).commit_after_save

    asyncio.run(exercise())


def test_doctor_report_abort_and_saved_config(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started = Event()
    aborted = Event()
    calls = []

    def doctor(config: Config, project: str, *, build: bool, abort: Event) -> DoctorReport:
        calls.append((config.project(project).base_branch, build))
        started.set()
        if build and abort.wait(5):
            aborted.set()
        return DoctorReport(project, "host", "today", "codex", None, [
            Check("Repo", "ok", "present"), Check("Sandbox", "fail", "Repair sandbox write permissions"),
            Check("Build", "skip", "no build")], {"sandbox_write": False}, [])

    monkeypatch.setattr(settings, "run_doctor", doctor)

    async def exercise() -> None:
        app = OrchApp(load_config(path), project="sample")
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.press("comma")
            app.query_one("#field-base-branch", Input).value = "pending"
            await section(app, pilot, "Doctor")
            assert "Pending edits" in str(app.query_one("#doctor-pending", Static).content)
            await pilot.click("#doctor-quick")
            await app.workers.wait_for_complete()
            table = app.query_one("#doctor-report", DataTable)
            assert [str(table.get_row_at(i)[1]) for i in range(table.row_count)] == ["fail", "ok", "skip"]
            assert "Repair sandbox write" in str(table.get_row_at(0)[2])
            assert "sandbox_write: False" in str(app.query_one("#doctor-capabilities", Static).content)
            started.clear()
            await pilot.click("#doctor-full")
            assert started.is_set()
            await pilot.press("escape")
            assert aborted.is_set()
            assert calls == [("main", False), ("main", True)]
            await pilot.press("ctrl+z")
            assert not app.query_one(settings.SettingsView).doc.changed_paths

    asyncio.run(exercise())


def test_doctor_configured_checks(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path.write_text(SOURCE.split("    build:", 1)[0] + "    checks:\n      - name: lint\n        cmd: lint\n",
                    encoding="utf-8")

    def doctor(config: Config, project: str, *, build: bool, abort: Event) -> DoctorReport:
        return DoctorReport(project, "host", "today", "codex", None, [
            Check("sandbox_checks", "ok", "lint: ok")], {"sandbox_checks": True, "sandbox_write": True}, [])

    monkeypatch.setattr(settings, "run_doctor", doctor)

    async def exercise() -> None:
        app = OrchApp(load_config(path), project="sample")
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.press("comma")
            await section(app, pilot, "Doctor")
            await pilot.click("#doctor-full")
            await app.workers.wait_for_complete()
            summary = str(app.query_one("#doctor-capabilities", Static).content)
            assert "sandbox_checks: True" in summary and "sandbox_write: True" in summary
            assert "sandbox_build" not in summary and "sandbox_tests" not in summary
            assert "validation: auto → agent+verify" in summary

    asyncio.run(exercise())


def test_reviewer_profile_cannot_be_removed(path: Path) -> None:
    source = SOURCE.replace("[default, quick]", "[default]") + "roles: {reviewer: {profile: quick}}\n"
    path.write_text(source, encoding="utf-8")
    doc = ConfigDoc.load(path)
    doc.set(("roles", "reviewer", "timeout_min"), 20)
    assert "timeout_min" not in doc.render()

    async def exercise() -> None:
        app = OrchApp(load_config(path))
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.press("comma")
            await section(app, pilot, "Profiles")
            app.query_one("#settings-table", DataTable).move_cursor(row=1)
            await click(app, pilot, "#entry-remove")
            message = app.query_one("#settings-message", Static)
            await until(lambda: "roles.reviewer.profile" in str(message.content))
            assert rows(app) == 2

    asyncio.run(exercise())


def test_collection_forms_and_disk_conflict(path: Path) -> None:
    async def exercise() -> None:
        app = OrchApp(load_config(path))
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.press("comma")
            await section(app, pilot, "Profiles")
            await switch(app, pilot, click(app, pilot, "#entry-add"))
            app.screen.query_one("#field-name", Input).value = "cancelled"
            await switch(app, pilot, click(app, pilot, "#cancel"))
            assert rows(app) == 2
            await switch(app, pilot, click(app, pilot, "#entry-add"))
            app.screen.query_one("#field-name", Input).value = "extra"
            app.screen.query_one("#field-model", Input).value = "new-model"
            await switch(app, pilot, click(app, pilot, "#confirm"))
            await until(lambda: rows(app) == 3)
            app.query_one("#settings-table", DataTable).move_cursor(row=2)
            await click(app, pilot, "#entry-remove")
            await until(lambda: rows(app) == 2)

            await section(app, pilot, "Routing")
            await switch(app, pilot, click(app, pilot, "#entry-add"))
            app.screen.query_one("#field-tags", TextArea).text = "core\nfix"
            await switch(app, pilot, click(app, pilot, "#confirm"))
            await pilot.press("2")
            await section(app, pilot, "Tests")
            await switch(app, pilot, click(app, pilot, "#entry-add"))
            timeout_pass = app.screen.query_one("#field-timeout-is-pass", Switch)
            assert not timeout_pass.value
            timeout_pass.value = True
            app.screen.query_one("#field-name", Input).value = "unit"
            app.screen.query_one("#field-cmd", TextArea).text = "cmd1\ncmd2"
            # The long row dialog scrolls to reveal its Apply action.
            app.screen.query_one("#confirm").focus()
            await switch(app, pilot, pilot.press("enter"))
            await until(lambda: rows(app) == 2)
            app.query_one("#settings-table", DataTable).move_cursor(row=1)
            await switch(app, pilot, click(app, pilot, "#entry-edit"))
            timeout_pass = app.screen.query_one("#field-timeout-is-pass", Switch)
            assert timeout_pass.value
            timeout_pass.value = False
            app.screen.query_one("#field-pass-if-log-forbid", TextArea).text = "Failure"
            app.screen.query_one("#confirm").focus()
            await switch(app, pilot, pilot.press("enter"))
            await switch(app, pilot, pilot.press("ctrl+s"))
            await switch(app, pilot, click(app, pilot, "#confirm"))
            config = load_config(path)
            assert config.routing.rules[0].tags == ["core", "fix"]
            test = config.project("sample").tests[1]
            assert not test.timeout_is_pass
            assert (test.name, test.cmd, test.pass_if.log_forbid) == ("unit", "cmd1\ncmd2", ["Failure"])

            await section(app, pilot, "Repository")
            assert app.query_one("#field-delete-branch-after-merge", Switch).value
            assert app.query_one("#field-branch-name", Input).value == "orch/{id}"
            assert app.query_one("#field-merge-method", Select).value == "merge-commit"
            app.query_one("#field-base-branch", Input).value = "unsaved"
            await pilot.pause()
            await switch(app, pilot, pilot.press("ctrl+s"))
            external = path.read_bytes().replace(b"base_branch: main", b"base_branch: external")
            path.write_bytes(external)
            await switch(app, pilot, click(app, pilot, "#confirm"))
            assert path.read_bytes() == external
            assert app.query_one("#conflict-line").display
            assert app.query_one("#settings-save", Button).disabled
            await click(app, pilot, "#settings-reload")
            await until(lambda: any(field.value == "external"
                                    for field in app.query("#field-base-branch").results(Input)))
            assert not app.query_one("#conflict-line").display
    asyncio.run(exercise())


def test_empty_sections_and_comment_preserving_list_insert(path: Path) -> None:
    original = SOURCE.replace("limits:\n  max_parallel_workers: 2    # 并发", "limits:   # 并发").replace(
        '      - name: smoke\n        cmd: "run smoke"', '      - { name: smoke, cmd: "run smoke" }   # keep')
    path.write_bytes(original.encode("utf-8"))
    doc = ConfigDoc.load(path)
    doc.set(("limits", "max_parallel_workers"), 3)
    tests = ("projects", "sample", "tests")
    doc.set(tests, [*doc.get(tests), {"name": "second", "cmd": "check"}])
    text = doc.render()
    assert "# 并发" in text and '      - { name: smoke, cmd: "run smoke" }   # keep' in text
    assert not doc.validate(text)
    doc.save(text, backup_dir=path.parent / "backups")
    assert load_config(path).limits.max_parallel_workers == 3
    doc.set(("projects", "sample", "validation"), "auto")
    assert not doc.changed_paths



def test_worker_type_switch_to_antigravity(path: Path) -> None:
    from orch.tui.settings import SettingsView

    doc = ConfigDoc.load(path)
    doc.set(("workers", "agy", "type"), "antigravity")
    assert doc._default(("workers", "agy", "mode")) == "accept-edits"
    assert doc._default(("workers", "agy", "sandbox")) is True

    config = load_config(path)

    async def exercise() -> None:
        app = OrchApp(config)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("comma")
            await section(app, pilot, "Workers")
            assert app.query_one("#field-type", Select).region.height == 1
            preflight = app.query_one("#field-sandbox-preflight", Switch)
            preflight.focus()
            await pilot.pause()
            assert preflight.region.height == 1
            assert app.query_one("#field-common-args", TextArea).region.height == 4
            assert app.query_one("#field-home", Input).region.height == 1
            view = app.query_one(SettingsView)
            view.change_worker_type(("codex",), "antigravity")
            await pilot.pause()
            await pilot.click("#confirm")
            await pilot.pause()
            assert view.doc is not None
            worker = view.doc.get(("workers", "codex"))
            assert isinstance(worker, dict)
            assert worker["type"] == "antigravity"
            assert worker["executable"] == "agy"
            assert "wrapper" not in worker
            assert "common_args" not in worker
            assert not view.doc.validate(view.doc.render())

    asyncio.run(exercise())
