import asyncio
from pathlib import Path

import pytest

pytest.importorskip("textual")
pytest.importorskip("ruamel.yaml")
from textual.widgets import Button, DataTable, Input, Select, Static, TextArea

from orch.config import load_config
from orch.doctor import Check, DoctorReport
from orch.project_setup import create_empty_repo
from orch.tui import wizard
from orch.tui.app import OrchApp


@pytest.mark.parametrize("new", [False, True])
def test_wizard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new: bool) -> None:
    identity = tmp_path / "gitconfig"
    identity.write_text("[user]\n name = Example\n email = test@example.invalid\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(identity))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    if new:
        monkeypatch.setenv("ORCH_HOME", str(tmp_path))
    path = tmp_path / "orch.yaml"
    path.write_text("version: 1\nserver: {data_dir: state}\ncodex: {wrapper: codex}\n"
                    "profiles: {default: {model: example, effort: low}}\n", encoding="utf-8")
    repo = tmp_path / "app"
    if not new:
        create_empty_repo(tmp_path, "app")
        (repo / "pyproject.toml").touch()
    runs = []
    def doctor(config: object, name: str, *, build: bool, abort: object) -> DoctorReport:
        runs.append(build)
        return DoctorReport(name, "", "", "", None, [Check("repository", "ok", "local")], {}, [])
    monkeypatch.setattr(wizard, "run_doctor", doctor)

    async def pilot_test() -> None:
        app = OrchApp(load_config(path))
        async with app.run_test(size=(120, 44)) as pilot:
            await pilot.press("comma")
            if new:
                await pilot.click("#settings-add-project")
            else:
                await pilot.press("n")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, wizard.ProjectWizard)
            next_button = screen.query_one("#wizard-next", Button)
            async def next_step() -> None:
                await pilot.pause(0.35)  # Textual debounces successive presses of the same button.
                assert await pilot.click("#wizard-next")
            screen.query_one("#repo-path", Input).value = str(tmp_path / "missing")
            await pilot.pause()
            assert next_button.disabled and screen.step == 0
            if new:
                screen.query_one("#source", Select).value = "new"
                screen.query_one("#repo-name", Input).value = "app"
                screen.query_one("#initial-branch", Input).value = "trunk"
            screen.query_one("#repo-path", Input).value = str(tmp_path if new else repo)
            await pilot.pause()
            assert not next_button.disabled
            await next_step()
            assert screen.step == 1
            name = screen.query_one("#project-name", Input)
            assert name.value == "app"
            name.value = "../unsafe"
            await pilot.pause()
            assert next_button.disabled
            name.value = "my-app"
            await pilot.pause()
            await next_step()
            assert screen.step == 2
            if not new:
                assert screen.query_one("#build-system", Select).value == "python"
                assert screen.tests[0]["cmd"] == "python -m pytest -q"
            await pilot.click("#test-add")
            app.screen.query_one("#field-name", Input).value = "smoke"
            app.screen.query_one("#field-cmd", TextArea).text = "fake test"
            app.screen.query_one("#confirm", Button).focus()
            await pilot.press("enter")
            await pilot.pause()
            assert app.screen is screen
            assert screen.tests and screen.tests[-1]["cmd"] == "fake test"
            await next_step()
            assert screen.step == 3
            screen.query_one("#field-sandbox", Select).value = "danger-full-access"
            screen.query_one("#field-max-changed-files", Input).value = "5"
            await next_step()
            assert screen.step == 4
            diff = str(screen.query_one("#wizard-diff", Static).content)
            assert "+++ b/orch.yaml" in diff and "my-app:" in diff and "fake test" in diff
            assert "my-app.yaml" in str(screen.query_one("#planning-files", Static).content)
            await pilot.click("#wizard-back")
            assert screen.step == 3 and (repo.exists() is not new)
            await next_step()
            await pilot.pause(0.35)
            assert screen.step == 4
            assert not load_config(path).projects and not (tmp_path / "plans").exists()
            await next_step()
            await pilot.pause()
            assert screen.step == 5 and repo.is_dir(), screen.query_one("#wizard-error", Static).content
            assert runs == [False]
            assert screen.query_one("#doctor-results", DataTable).row_count == 1
            await pilot.click("#full-doctor")
            await pilot.pause()
            assert runs == [False, True]
            await next_step()
            await pilot.pause()
            assert app.project == "my-app" and app.view.mode == "settings"
            project = app.config.project("my-app")
            assert project.max_changed_files == 5 and project.tests[-1].name == "smoke"
            assert project.base_branch == ("trunk" if new else "main")
            assert project.plan_path.is_file()
            if new:
                from orch.onboarding import require_approved

                require_approved(load_config(path), project)
                assert (project.planning_dir / "approved.json").is_file()
    asyncio.run(pilot_test())
