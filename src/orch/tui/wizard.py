"""Local project setup, with a source-preserving review before the first write."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from pathlib import Path
from threading import Event
from typing import Any

from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, Label, Select, Static

from orch import onboarding
from orch.config import ConfigError, load_config
from orch.config_doc import ConfigDoc
from orch.doctor import run_doctor
from orch.project_setup import (BuildGuess, default_worktree_root, detect_build, inspect_repo,
                                new_repo_target, pending_planning, preview_project, project_snippet,
                                save_project, validate_name)
from orch.tui.settings import EntryDialog, FieldControl, PROJECT_FIELDS, TEST_FIELDS
from orch.worktree import WorktreeError, git, verify_base_branch


class ProjectWizard(ModalScreen[str | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    STEPS = ("Source", "Project", "Build & tests", "Sandbox & validation", "Review", "Doctor")
    DEFAULT_CSS = """
    ProjectWizard { align: center middle; background: $background 70%; }
    #wizard { width: 86; max-width: 98%; height: 94%; padding: 0 1; border: round $accent; background: $surface; }
    #wizard-heading { text-style: bold; color: $accent; }
    ProjectWizard VerticalScroll { height: 1fr; }
    ProjectWizard Horizontal, ProjectWizard FieldControl, #new-fields { height: auto; }
    ProjectWizard TextArea { height: 4; }
    ProjectWizard Button { min-width: 9; margin-right: 1; }
    ProjectWizard DataTable { height: auto; max-height: 20; }
    #wizard-error, ProjectWizard .field-note { color: $warning; height: auto; }
    """

    def __init__(self, doc: ConfigDoc) -> None:
        super().__init__()
        self.original = doc
        self.step = 0
        self.repo: Path | None = None
        self.branch: str | None = None
        self.guesses: dict[str, BuildGuess] = {}
        self.tests: list[dict[str, Any]] = []
        self.review_doc: ConfigDoc | None = None
        self.edits = onboarding.ReviewedEdits("")
        self.text = ""
        self.abort = Event()

    def compose(self) -> ComposeResult:
        with Vertical(id="wizard"):
            yield Label(id="wizard-heading")
            with VerticalScroll(id="step-0"):
                yield Select([("Existing repository", "existing"), ("New empty repository", "new")],
                             value="existing", allow_blank=False, id="source")
                yield Label("Repository path", id="path-label")
                yield Input(id="repo-path")
                with Vertical(id="new-fields"):
                    yield Label("Repository folder name")
                    yield Input(id="repo-name")
                    yield Label("Initial branch")
                    yield Input("main", id="initial-branch")
                    yield Static(id="result-path", markup=False)
            with VerticalScroll(id="step-1"):
                yield Label("Project name")
                yield Input(id="project-name")
                yield Label("Base branch")
                yield Select([], id="base-branch")
                yield Label("Worktree root")
                yield Input(id="worktree-root")
            with VerticalScroll(id="step-2"):
                yield Label("Build system")
                yield Select.from_values(["none"], allow_blank=False, id="build-system")
                yield Static(id="guess-note")
                for ident, label in (("build-cmd", "Build command"), ("build-cwd", "Working directory"),
                                     ("build-timeout", "Build timeout (minutes)")):
                    yield Label(label)
                    yield Input(id=ident)
                yield Label("Error parser")
                yield Select.from_values(["none", "msbuild"], allow_blank=False, id="error-parser")
                yield Label("Tests")
                yield DataTable(id="wizard-tests", cursor_type="row")
                with Horizontal():
                    for action in ("add", "edit", "remove"):
                        yield Button(action.title(), id="test-" + action)
            with VerticalScroll(id="step-3"):
                for f in PROJECT_FIELDS["Sandbox & validation"] + PROJECT_FIELDS["Guards"]:
                    if f.key not in ("worker_temp", "artifact_paths", "standing_rules"):
                        yield FieldControl(f, (), f.default)
            with VerticalScroll(id="step-4"):
                yield Static(id="wizard-diff", markup=False)
                yield Static(id="planning-files", markup=False)
            with VerticalScroll(id="step-5"):
                yield Static(id="doctor-state", markup=False)
                yield DataTable(id="doctor-results")
                yield Button("Run full doctor", id="full-doctor")
            yield Static(id="wizard-error", markup=False)
            with Horizontal():
                yield Button("Back", id="wizard-back")
                yield Button("Next", id="wizard-next", variant="primary")
                yield Button("Cancel", id="wizard-cancel")

    def on_mount(self) -> None:
        self.query_one("#wizard-tests", DataTable).add_columns("Name", "Command", "Directory", "Timeout (s)")
        self.query_one("#doctor-results", DataTable).add_columns("Check", "Status", "Detail")
        self.show_step()

    def on_unmount(self) -> None:
        self.abort.set()

    def input_value(self, ident: str) -> str:
        return self.query_one("#" + ident, Input).value

    def selected(self, ident: str) -> str:
        value = self.query_one("#" + ident, Select).value
        return "" if value is Select.NULL else str(value)

    def show_step(self) -> None:
        for index in range(len(self.STEPS)):
            self.query_one(f"#step-{index}").display = index == self.step
        self.query_one("#wizard-heading", Label).update(f"Add project · {self.step + 1}/6 · {self.STEPS[self.step]}")
        self.query_one("#wizard-back").display = 0 < self.step < 5
        self.query_one("#wizard-cancel").display = self.step < 5
        self.query_one("#wizard-next", Button).label = {4: "Save", 5: "Finish"}.get(self.step, "Next")
        self.validate_step()
        first = self.query_one(f"#step-{self.step}").query("Select, Input").first() if self.step < 4 else None
        (first or self.query_one("#wizard-next")).focus()

    def source_path(self) -> Path:
        raw = self.input_value("repo-path")
        if not raw.strip():
            raise ConfigError("Enter a directory path")
        return Path(raw).expanduser().resolve()

    @on(Input.Changed)
    @on(Select.Changed)
    def changed(self, event: Input.Changed | Select.Changed) -> None:
        if isinstance(event, Select.Changed) and event.select.id == "build-system":
            system = self.selected("build-system")
            if system in self.guesses and event.value == system:
                self.fill_guess(self.guesses[system])
        self.validate_step()

    @on(FieldControl.Edited)
    def guard_changed(self, event: FieldControl.Edited) -> None:
        event.field_control.mark(True)
        self.validate_step()

    def validate_step(self) -> bool:
        error = ""
        try:
            if self.step == 0:
                new = self.selected("source") == "new"
                self.query_one("#new-fields").display = new
                self.query_one("#path-label", Label).update("Parent directory" if new else "Repository path")
                path = self.source_path()
                if new:
                    name = self.input_value("repo-name")
                    self.query_one("#result-path", Static).update(str(path / name))
                    new_repo_target(path, name, self.input_value("initial-branch"))
                elif not path.is_dir() or git(["rev-parse", "--is-inside-work-tree"], path, check=False).strip() != "true":
                    raise ConfigError(f"{path}: expected a git work tree")
            elif self.step == 1:
                existing = self.original.get(("projects",), {})
                validate_name(self.input_value("project-name"), existing if isinstance(existing, dict) else {})
                if not self.selected("base-branch") or not self.input_value("worktree-root").strip():
                    raise ConfigError("Choose a base branch and a worktree root")
            elif self.step == 2:
                if self.input_value("build-cmd"):
                    if not self.input_value("build-cwd").strip() or int(self.input_value("build-timeout")) < 1:
                        raise ConfigError("Build requires a working directory and a positive timeout")
            elif self.step == 3:
                self.guard_values()
        except (ValueError, OSError, ConfigError, WorktreeError) as exc:
            error = str(exc)
        self.query_one("#wizard-error", Static).update(error)
        if self.step != 5:
            self.query_one("#wizard-next").disabled = bool(error)
        return not error

    def guard_values(self) -> dict[str, Any]:
        values = {}
        for control in self.query(FieldControl):
            value, error = control.read()
            if error:
                raise ConfigError(error)
            values[control.field.key] = value
        return values

    def configure_source(self) -> None:
        path = self.source_path()
        if self.selected("source") == "new":
            branch = self.input_value("initial-branch")
            repo = new_repo_target(path, self.input_value("repo-name"), branch)
            branches, default = [branch], branch
        else:
            branch = None
            info = inspect_repo(path)
            repo, branches, default = info.root, info.branches, info.default_branch or ""
            if not branches:
                raise ConfigError(f"{repo}: a local branch with a commit is required")
        if (repo, branch) != (self.repo, self.branch):
            self.repo, self.branch = repo, branch
            self.query_one("#project-name", Input).value = repo.name
            self.query_one("#worktree-root", Input).value = str(default_worktree_root(repo))
            base = self.query_one("#base-branch", Select)
            base.set_options([(b, b) for b in branches])
            base.value = default if default in branches else Select.NULL
            guesses = [BuildGuess("none")] if branch else detect_build(repo)
            self.guesses = {g.system: g for g in guesses}
            self.guesses.setdefault("none", BuildGuess("none"))
            selector = self.query_one("#build-system", Select)
            selector.set_options([(s, s) for s in self.guesses])
            selector.value = guesses[0].system
            self.fill_guess(guesses[0])

    def fill_guess(self, guess: BuildGuess) -> None:
        build = guess.build or {}
        self.query_one("#build-cmd", Input).value = build.get("cmd", "")
        self.query_one("#build-cwd", Input).value = build.get("cwd", ".")
        self.query_one("#build-timeout", Input).value = str(build.get("timeout_min", 20))
        self.query_one("#error-parser", Select).value = build.get("error_parser", "none")
        self.query_one("#guess-note", Static).update(guess.note)
        self.tests = deepcopy(guess.tests)
        self.show_tests()

    def show_tests(self) -> None:
        table = self.query_one("#wizard-tests", DataTable)
        table.clear()
        for t in self.tests:
            table.add_row(*[Content(str(t[k])) for k in ("name", "cmd", "cwd", "timeout_sec")])
        for ident in ("test-edit", "test-remove"):
            self.query_one("#" + ident).disabled = not self.tests

    def edit_test(self, action: str) -> None:
        i = self.query_one("#wizard-tests", DataTable).cursor_row
        if action == "test-remove":
            del self.tests[i]
            self.show_tests()
            return
        new = action == "test-add"

        def apply(values: dict[str, Any] | None) -> None:
            if values is not None:
                if new:
                    self.tests.append(values)
                else:
                    self.tests[i] = values
                self.show_tests()
        self.app.push_screen(EntryDialog("Test", TEST_FIELDS[:4], {} if new else self.tests[i], set()), apply)

    def review(self) -> None:
        name = self.input_value("project-name")
        build = None
        if cmd := self.input_value("build-cmd"):
            build = dict(cmd=cmd, cwd=self.input_value("build-cwd"), timeout_min=int(self.input_value("build-timeout")),
                         error_parser=self.selected("error-parser"))
        guess = BuildGuess(self.selected("build-system"), build, self.tests)
        worktrees = Path(self.input_value("worktree-root")).expanduser().resolve()
        assert self.repo is not None
        snippet = project_snippet(name, self.repo, self.selected("base-branch"), guess,
                                  config_path=self.original.path, worktree_root=worktrees, **self.guard_values())
        self.review_doc = deepcopy(self.original)
        self.text = preview_project(self.review_doc, name, snippet)
        self.edits = onboarding.reviewed_edits(self.review_doc, self.text)
        diff = self.edits.diff
        if self.original.changed_paths:
            diff = "This save includes your pending Settings edits.\n\n" + diff
        self.query_one("#wizard-diff", Static).update(diff)
        paths = pending_planning(self.original.path, name, snippet.get("planning_dir"))
        self.query_one("#planning-files", Static).update("Planning paths to create\n" + "\n".join(map(str, paths)))

    def action_cancel(self) -> None:
        if self.step < 5:
            self.dismiss(None)

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        ident = event.button.id
        if ident == "wizard-cancel":
            self.action_cancel()
        elif ident == "wizard-back":
            self.step -= 1
            self.show_step()
        elif ident in ("test-add", "test-edit", "test-remove"):
            self.edit_test(ident)
        elif ident == "full-doctor":
            self.start_doctor(True)
        elif ident == "wizard-next" and self.validate_step():
            name = self.input_value("project-name")
            try:
                if self.step == 0:
                    self.configure_source()
                elif self.step == 1 and self.branch is None:
                    assert self.repo is not None
                    verify_base_branch(self.repo, self.selected("base-branch"))
                elif self.step == 3:
                    self.review()
                elif self.step == 4:
                    assert self.review_doc is not None and self.repo is not None
                    save_project(self.review_doc, self.text, name, self.repo, self.selected("base-branch"),
                                 initial_branch=self.branch)
                    self.edits.approve()
                elif self.step == 5:
                    self.dismiss(name)
                    return
            except (ConfigError, OSError, WorktreeError, ValueError) as exc:
                self.query_one("#wizard-error", Static).update(str(exc))
                return
            self.step += 1
            self.show_step()
            if self.step == 5:
                self.start_doctor(False)

    def start_doctor(self, full: bool) -> None:
        self.query_one("#wizard-next").disabled = True
        self.query_one("#full-doctor").disabled = True
        self.query_one("#doctor-state", Static).update("Running full doctor…" if full else "Running quick doctor…")
        self.diagnose(full)

    @work(exclusive=True)
    async def diagnose(self, full: bool) -> None:
        try:
            config = load_config(self.original.path)
            report = await asyncio.to_thread(run_doctor, config, self.input_value("project-name"), build=full,
                                             abort=self.abort)
            table = self.query_one("#doctor-results", DataTable)
            table.clear()
            for check in sorted(report.checks, key=lambda c: c.status != "fail"):
                table.add_row(Content(check.name), Content(check.status), Content(check.detail), height=None)
            message = "Doctor finished"
        except Exception as exc:
            message = f"Doctor failed · {exc}"
        self.query_one("#doctor-state", Static).update(message)
        self.query_one("#full-doctor").disabled = False
        self.query_one("#wizard-next").disabled = False
