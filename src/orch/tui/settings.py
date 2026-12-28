"""Local configuration forms and project diagnostics."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any

from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.message import Message
from textual.suggester import SuggestFromList
from textual.widgets import Button, DataTable, Input, Label, OptionList, Select, Static, Switch, TextArea
from textual.widgets.option_list import Option

from orch import onboarding
from orch.config import (AGY_MODES, DEFAULT_BRANCH_NAME, MERGE_METHODS, AntigravityConfig, CodexConfig, Config, ConfigError,
                         EFFORTS, Limits, Project, SANDBOXES, TestSpec, load_config)
from orch.doctor import DoctorReport, run_doctor
from orch.home import default_data_dir, is_home_config
from orch.server_state import read_state
from orch.tui.config_doc import ConfigDoc, KeyPath, commit, git_status
from orch.tui.dialogs import CommitDialog, ConfigDiffDialog, Dialog
from orch.tui.view import SPINNER, key_hints


GLOBAL = ("Workers", "Profiles", "Routing", "Limits", "Server")
PROJECT = ("Repository", "Sandbox & validation", "Guards", "Build", "Tests", "Doctor")


@dataclass(frozen=True)
class Field:
    key: str
    default: Any = None
    kind: str = "text"
    choices: tuple[str, ...] = ()

    def path(self, prefix: KeyPath) -> KeyPath:
        return (*prefix, *self.key.split("."))


def choice(key: str, default: str, options: tuple[str, ...]) -> Field:
    return Field(key, default, "choice", options)


PROJECT_FIELDS = {
    "Repository": [Field("repo"), Field("base_branch"), Field("worktree_root"),
                   Field("branch_name", DEFAULT_BRANCH_NAME), choice("merge_method", "merge-commit", MERGE_METHODS),
                   Field("delete_branch_after_merge", Project.delete_branch_after_merge, "bool"),
                   choice("isolation", "worktree", ("worktree", "in-place")), Field("planning_dir", ".")],
    "Sandbox & validation": [choice("sandbox", "workspace-write", SANDBOXES),
                             choice("validation", "auto", ("auto", "orchestrator", "agent+verify")),
                             choice("worker_temp", "worktree", ("worktree", "inherit")),
                             Field("exclusive_tests", False, "bool"), Field("max_parallel_tasks", None, "int")],
    "Guards": [Field("forbidden_paths", [], "lines"), Field("max_changed_files", Project.max_changed_files, "int"),
               Field("artifact_paths", [], "lines"), Field("standing_rules")],
    "Build": [Field("cmd", None, "command"), Field("cwd", "."), Field("timeout_min", 20, "int"),
              choice("error_parser", "msbuild", ("msbuild", "none")), Field("warning_baseline")],
}
TEST_FIELDS = [Field("name"), Field("cmd", None, "command"), Field("cwd", "."),
               Field("timeout_sec", 120, "int"), Field("timeout_is_pass", TestSpec.timeout_is_pass, "bool"),
               Field("pass_if.no_crash", True, "bool"), Field("pass_if.log_forbid", [], "lines")]
LIMIT_FIELDS = [Field(key, value, "csv" if isinstance(value, list) else "int")
                for key, value in vars(Limits()).items()]
SERVER_FIELDS = [Field("host", "127.0.0.1"), Field("port", 8765, "int")]


class FieldControl(Vertical):
    DEFAULT_CSS = """
    FieldControl, FieldControl > .field-row { height: auto; }
    FieldControl .field-label { width: 28; }
    FieldControl Input, FieldControl Select, FieldControl TextArea { width: 1fr; }
    FieldControl Select, FieldControl SelectCurrent { height: 1; }
    FieldControl Switch { border: none !important; height: 1; width: auto; padding: 0; }
    FieldControl > .field-note { width: 1fr; height: auto; color: $error; }
    """

    class Edited(Message):
        def __init__(self, control: FieldControl) -> None:
            self.field_control = control
            super().__init__()

    def __init__(self, field: Field, prefix: KeyPath, initial: Any) -> None:
        super().__init__()
        self.field = field
        self.path = field.path(prefix)
        self.initial = initial
        self.display_value: Any = initial

    def compose(self) -> ComposeResult:
        f, value = self.field, self.initial
        ident = "field-" + f.key.replace(".", "-").replace("_", "-")
        with Horizontal(classes="field-row"):
            yield Label(f.key, classes="field-label", markup=False)
            if f.kind == "choice":
                options = list(f.choices)
                if value and value not in options:
                    options.append(value)
                self.display_value = value or Select.NULL
                yield Select([(s, s) for s in options], value=self.display_value,
                             allow_blank=not value, id=ident, compact=True)
            elif f.kind == "bool":
                self.display_value = bool(value)
                yield Switch(bool(value), id=ident)
            elif f.kind in ("lines", "command"):
                content = "\n".join(value or []) if f.kind == "lines" else value or ""
                self.display_value = content
                yield TextArea(content, id=ident, tab_behavior="focus", compact=True)
            else:
                content = ", ".join(map(str, value)) if f.kind == "csv" and isinstance(value, list) else value
                self.display_value = "" if content is None else str(content)
                placeholder = ", ".join(f.choices)
                if f.key in {"task_timeout_min", "token_budget_per_task"}:
                    placeholder = "no limit"
                yield Input(self.display_value, id=ident, compact=True, placeholder=placeholder,
                            suggester=SuggestFromList(f.choices) if f.choices else None)
        note = Static("", classes="field-note", markup=False)
        note.display = False
        yield note

    def read(self) -> tuple[Any, str]:
        f = self.field
        if f.kind == "choice":
            value = self.query_one(Select).value
            return (None if value is Select.NULL else value), ""
        if f.kind == "bool":
            return self.query_one(Switch).value, ""
        if f.kind in ("lines", "command"):
            raw = self.query_one(TextArea).text
            return (raw.splitlines() if f.kind == "lines" else raw or None), ""
        raw = self.query_one(Input).value
        if f.kind in ("csv", "int"):
            if raw == "" and f.default is None:
                return None, ""
            minimum = 0 if f.key in ("auto_recover_driver", "unavailable_retries", "unavailable_backoff_s") else 1
            try:
                values = [int(v) for v in (raw.split(",") if f.kind == "csv" else [raw])]
                if min(values) >= minimum:
                    return (values if f.kind == "csv" else values[0]), ""
            except ValueError:
                pass
            return raw, f"{f.key} requires " + ("comma-separated integers" if f.kind == "csv" else "an integer") + f" ≥ {minimum}"
        return raw or None, ""

    def mark(self, modified: bool) -> None:
        self.query_one(".field-label", Label).update(self.field.key + (" •" if modified else ""))
        value, error = self.read()
        if self.field.key == "sandbox" and value == "danger-full-access":
            error = "Warning · worker has unrestricted filesystem access"
        note = self.query_one(".field-note", Static)
        note.update(error)
        note.display = bool(error)

    @on(Input.Changed)
    @on(Select.Changed)
    @on(Switch.Changed)
    @on(TextArea.Changed)
    def edited(self, event: Input.Changed | Select.Changed | Switch.Changed | TextArea.Changed) -> None:
        event.stop()
        value = event.text_area.text if isinstance(event, TextArea.Changed) else event.value
        if value != self.display_value:
            self.display_value = value
            self.post_message(self.Edited(self))


class EntryDialog(Dialog):
    """Collect a table row locally so Cancel never mutates the pending document."""
    DEFAULT_CSS = "EntryDialog TextArea { height: 5; }"

    def __init__(self, title: str, fields: list[Field], values: dict[str, Any], modified: set[str]) -> None:
        super().__init__()
        self.heading, self.fields, self.values = title, fields, values
        self.modified = modified

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Label(self.heading, classes="heading")
            for f in self.fields:
                yield FieldControl(f, (), self.values.get(f.key, f.default))
            yield Static("", id="entry-error", markup=False)
            with Horizontal():
                yield Button("Apply", id="confirm", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        for control in self.query(FieldControl):
            control.mark(control.field.key in self.modified)

    @on(FieldControl.Edited)
    def field_changed(self, event: FieldControl.Edited) -> None:
        event.field_control.mark(True)

    @on(Button.Pressed, "#confirm")
    def apply_entry(self) -> None:
        result = {}
        for control in self.query(FieldControl):
            value, error = control.read()
            if error or (control.field.key in ("name", "cmd", "use") and not value):
                self.query_one("#entry-error", Static).update(error or f"{control.field.key} is required")
                return
            result[control.field.key] = value
        self.dismiss(result)


class SettingsForm(VerticalScroll):
    def __init__(self, panel: SettingsView) -> None:
        super().__init__(id="settings-form")
        self.panel = panel

    def compose(self) -> ComposeResult:
        panel = self.panel
        if not panel.doc:
            return
        section, doc, project = panel.section, panel.doc, panel.scope
        prefix: KeyPath = ("projects", project)

        def fields(prefix: KeyPath, specs: Iterable[Field]) -> Iterable[FieldControl]:
            for spec in specs:
                yield FieldControl(spec, prefix, doc.get(spec.path(prefix), spec.default))

        if section in PROJECT_FIELDS:
            yield from fields((*prefix, "build") if section == "Build" else prefix, PROJECT_FIELDS[section])
            if section == "Guards":
                yield Static("Open the standing_rules file in your editor to edit its contents.", classes="form-note")
        elif section == "Limits":
            yield from fields(("limits",), LIMIT_FIELDS)
        elif section == "Server":
            yield Static("Server changes apply after a server restart.", classes="form-note")
            yield from fields(("server",), [*SERVER_FIELDS, Field("data_dir", default_data_dir(doc.path))])
        elif section == "Workers":
            for index, (name, base) in enumerate(panel.worker_paths().items()):
                yield Label(name, classes="heading worker-heading" if index else "heading", markup=False)
                yield from fields(base, [choice("type", "codex", ("codex", "claude-code", "antigravity"))])
                kind = doc.get((*base, "type"), "codex")
                if kind == "antigravity":
                    yield from fields(base, [
                        Field("executable", "agy"),
                        choice("mode", "accept-edits", AGY_MODES),
                        Field("sandbox", True, "bool"),
                        Field("common_args", [], "lines"),
                        Field("encoding", "utf-8"),
                    ])
                else:
                    codex = kind == "codex"
                    command = "executable" if not codex and "executable" in doc.get(base) else "wrapper"
                    yield from fields(base, [Field(command), Field("common_args", [], "lines"), Field("encoding", "utf-8")])
                    if codex:
                        yield from fields(base, [Field("sandbox_preflight", True, "bool"),
                                                 Field("sandbox_repair_hint"), Field("home")])
        elif section in ("Profiles", "Routing", "Tests"):
            table = DataTable(id="settings-table", cursor_type="row", show_row_labels=False)
            panel.populate_entries(table)
            yield table
            with Horizontal(classes="buttons"):
                yield Button("Add", id="entry-add")
                yield Button("Edit", id="entry-edit")
                yield Button("Remove", id="entry-remove")
            if section == "Routing":
                profiles = tuple(doc.get(("profiles",), {}))
                default = "default" if "default" in profiles else next(iter(profiles), "")
                yield from fields(("routing",), [choice("default", default, profiles)])
                yield from fields(("routing", "escalate"), [Field("after_fix_rounds", 2, "int"),
                                                           Field("ladder", [], "lines")])
        elif section == "Doctor":
            yield Static(id="doctor-pending", markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Run doctor", id="doctor-full")
                yield Button("Run quick (no build)", id="doctor-quick")
                yield Button("Abort", id="doctor-abort")
            yield Static(id="doctor-state", markup=False)
            yield DataTable(id="doctor-report", cursor_type="row", show_row_labels=False)
            yield Static(id="doctor-capabilities", markup=False)


class SettingsView(Vertical):
    DEFAULT_CSS = """
    SettingsView { height: 1fr; }
    #settings-body { height: 1fr; }
    #settings-sections { width: 23; border-right: solid $panel; }
    #settings-form { width: 1fr; padding: 0 1; }
    #settings-form FieldControl TextArea { height: 4; }
    #settings-form > .form-note { height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    SettingsView .buttons, #settings-footer, #scope-line, #conflict-line { height: auto; }
    SettingsView Button { min-width: 8; margin-right: 1; }
    #settings-footer { align-vertical: middle; }
    #settings-scope { width: 1fr; text-style: bold; }
    #settings-table, #doctor-report { height: auto; max-height: 25; }
    #settings-validation, #settings-message, #settings-hints { height: auto; }
    #settings-form .heading { text-style: bold; color: $accent; }
    #settings-form > .worker-heading { margin-top: 1; }
    #conflict-line { background: $error-muted; }
    """

    def __init__(self, config: Config) -> None:
        super().__init__(id="settings")
        self.config = config
        self.doc: ConfigDoc | None = None
        self.scope: str | None = None
        self.section = ""
        self.errors: list[str] = []
        self.conflict = False
        self.restart_dir: Path | None = None
        self.server_dir = config.server.data_dir
        self.commit_needed = False
        self.commit_message = ""
        self.reports: dict[str, tuple[DoctorReport, str]] = {}
        self.abort_event: Event | None = None
        self.running_project = ""
        self.started = 0.0
        self.section_paths: dict[KeyPath, str] = {}

    def compose(self) -> ComposeResult:
        with Horizontal(id="scope-line"):
            yield Static(id="settings-scope", markup=False)
            yield Button("+ Add project", id="settings-add-project")
            yield Button("Review setup", id="settings-setup", variant="primary")
            yield Button("Switch to Global", id="settings-global")
        with Horizontal(id="conflict-line"):
            yield Label("orch.yaml changed on disk")
            yield Button("Reload", id="settings-reload")
        with Horizontal(id="settings-body"):
            yield OptionList(id="settings-sections")
            yield SettingsForm(self)
        yield Static(id="settings-validation", markup=False)
        yield Static(id="settings-message", markup=False)
        yield Static(id="settings-hints", markup=False)
        with Horizontal(id="settings-footer"):
            yield Button("Ctrl+S Review & save", id="settings-save")
            yield Button("Ctrl+Z Discard", id="settings-discard")
            yield Label("Commit after save")
            yield Switch(id="commit-after-save")

    def on_mount(self) -> None:
        self.query_one("#conflict-line").display = False
        self.query_one("#settings-setup").display = False
        self.query_one("#commit-after-save", Switch).value = self.app.commit_after_save
        self.set_interval(0.5, self.tick)

    def on_unmount(self) -> None:
        if self.abort_event:
            self.abort_event.set()

    def open_scope(self, project: str) -> None:
        if project == self.scope:
            return
        self.scope = project
        self.section = (PROJECT if project else GLOBAL)[0]
        self.query_one("#settings-scope", Static).update("Project " + project if project else "Global")
        self.query_one("#settings-add-project").display = not project
        self.query_one("#settings-global").display = bool(project)
        self.update_setup_button()
        if self.doc is None:
            self.reload()
        else:
            self.redraw()

    def reload(self) -> None:
        try:
            load_config(self.config.path)
            self.doc = ConfigDoc.load(self.config.path)
        except ConfigError as exc:
            self.message(str(exc))
            self.query_one("#settings-save").disabled = True
            self.query_one("#conflict-line").display = True
            return
        self.section_paths.clear()
        self.conflict = False
        self.query_one("#conflict-line").display = False
        self.message("")
        self.redraw()

    def message(self, text: str) -> None:
        self.query_one("#settings-message", Static).update(text)

    def add_project(self) -> None:
        from orch.tui.wizard import ProjectWizard

        if self.scope == "" and self.doc is not None:
            self.app.push_screen(ProjectWizard(self.doc), self.app.project_added)

    def worker_paths(self) -> dict[str, KeyPath]:
        entries = {name: ("workers", name) for name in self.doc.get(("workers",), {})}
        if self.doc.get(("codex",)) is not None:
            entries["codex"] = ("codex",)
        return entries

    def redraw(self) -> None:
        self.call_next(self.rebuild_form)

    async def rebuild_form(self) -> None:
        if not self.is_attached:
            return
        form = self.query_one(SettingsForm)
        section = self.section
        await form.recompose()
        if not form.is_attached or section != self.section:
            return
        if section == "Doctor":
            self.show_doctor()
        self.validate_form()

    def populate_entries(self, table: DataTable) -> None:
        table.clear(columns=True)
        if self.section == "Profiles":
            table.add_columns("Name", "Model", "Effort", "Worker")
            for name, row in self.doc.get(("profiles",), {}).items():
                row = row or {}
                table.add_row(*map(Content, (name, row.get("model", "default"), row.get("effort", "default"),
                                             row.get("worker", "codex"))), key=name)
        elif self.section == "Routing":
            table.add_columns("Tags", "Profile")
            for i, row in enumerate(self.doc.get(("routing", "rules"), [])):
                table.add_row(Content(", ".join(row.get("tags", []))), Content(row["use"]), key=str(i))
        else:
            table.add_columns("Name", "Command")
            for i, row in enumerate(self.doc.get(("projects", self.scope, "tests"), []) or []):
                table.add_row(Content(row["name"]), Content(row["cmd"]), key=str(i))

    def validate_form(self) -> None:
        doc = self.doc
        paths = doc.changed_paths
        self.errors = doc.validate(doc.render())
        for control in self.query(FieldControl):
            control.mark(any(p == control.path[:len(p)] or control.path == p[:len(control.path)] for p in paths))
            _, error = control.read()
            if error and not any(control.field.key in msg for msg in self.errors):
                self.errors.append(error)
        status = f"{len(self.errors)} errors\n" + "\n".join(self.errors) if self.errors else "valid"
        self.query_one("#settings-validation", Static).update(status)
        self.query_one("#settings-save").disabled = bool(self.errors or self.conflict or not paths)
        sections = PROJECT if self.scope else GLOBAL
        options = self.query_one("#settings-sections", OptionList)
        if [option.id for option in options.options] != list(sections):
            options.clear_options().add_options([Option(s, id=s) for s in sections])
            options.highlighted = sections.index(self.section)
        for i, section in enumerate(sections):
            dirty = any(s == section and (not self.scope or prefix[:2] == ("projects", self.scope))
                        and any(prefix[:len(p)] == p or p[:len(prefix)] == prefix for p in paths)
                        for prefix, s in self.section_paths.items())
            options.replace_option_prompt_at_index(i, section + (" •" if dirty else ""))
        if self.section == "Doctor":
            self.query_one("#doctor-pending", Static).update(
                "Pending edits · doctor uses the saved config. Ctrl+S to review and save first." if paths
                else "Doctor uses the saved config on disk.")

    @on(OptionList.OptionSelected, "#settings-sections")
    def select_section(self, event: OptionList.OptionSelected) -> None:
        if event.option.id and self.section != event.option.id:
            self.section = event.option.id
            self.message("")
            self.redraw()

    @on(FieldControl.Edited)
    def edit_field(self, event: FieldControl.Edited) -> None:
        control = event.field_control
        if not control.is_attached or not self.doc:
            return
        value, _ = control.read()
        if control.field.key == "type":
            self.change_worker_type(control.path[:-1], value)
            return
        self.doc.set(control.path, value, control.field.default)
        self.section_paths[control.path] = self.section
        self.validate_form()

    def change_worker_type(self, prefix: KeyPath, kind: str) -> None:
        """Review removal of type-specific keys, including migration of a legacy worker."""
        def convert(doc: ConfigDoc) -> None:
            target = prefix
            if prefix == ("codex",):
                target = ("workers", "codex")
                doc.set(target, doc.get(prefix))
                doc.remove(prefix)
            prev = doc.get((*target, "type"), "codex")
            if kind == "codex":
                allowed = {"type", *CodexConfig.__dataclass_fields__}
                if prev == "antigravity":
                    exe = doc.get((*target, "executable"))
                    doc.set((*target, "wrapper"), "codex" if not exe or exe == "agy" else exe)
                    if "common_args" in doc.get(target):
                        doc.remove((*target, "common_args"))
                elif "executable" in doc.get(target):
                    doc.set((*target, "wrapper"), doc.get((*target, "executable")))
            elif kind == "antigravity":
                allowed = {"type", *AntigravityConfig.__dataclass_fields__} - {"name"}
                if prev != "antigravity":
                    doc.set((*target, "executable"), "agy")
                    if "common_args" in doc.get(target):
                        doc.remove((*target, "common_args"))
            else:
                allowed = {"type", "common_args", "encoding", "executable", "wrapper", "permission_mode"}
                if prev == "antigravity" and "common_args" in doc.get(target):
                    doc.remove((*target, "common_args"))
            doc.set((*target, "type"), kind)
            for key in list(doc.get(target)):
                if key not in allowed:
                    doc.remove((*target, key))

        preview = ConfigDoc(self.doc.path, self.doc.render().encode("utf-8"))
        convert(preview)

        def apply(confirmed: bool | None) -> None:
            if confirmed:
                convert(self.doc)
                self.section_paths[prefix] = "Workers"
            self.redraw()

        self.app.push_screen(ConfigDiffDialog(preview.diff(preview.render()),
                             heading="Review worker type change", confirm="Apply"), apply)

    @on(Switch.Changed, "#commit-after-save")
    def preference(self, event: Switch.Changed) -> None:
        if event.value != self.app.commit_after_save:
            self.app.commit_after_save = event.value
            try:
                self.app.save_preferences()
            except OSError as exc:
                self.message(str(exc))

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "settings-add-project":
                self.add_project()
            case "settings-setup":
                self.review_setup()
            case "settings-global":
                self.app.action_jump(0)
            case "settings-save":
                self.review()
            case "settings-discard" | "settings-reload":
                self.reload()
            case "entry-add" | "entry-edit" | "entry-remove":
                self.entry(event.button.id)
            case "doctor-quick" | "doctor-full":
                self.start_doctor(event.button.id == "doctor-full")
            case "doctor-abort":
                self.action_abort_doctor()

    @on(DataTable.RowSelected, "#settings-table")
    def edit_row(self) -> None:
        self.entry("entry-edit")

    def entry(self, action: str) -> None:
        table = self.query_one("#settings-table", DataTable)
        add = action == "entry-add"
        if not add and not table.row_count:
            return
        row = None if add else table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        doc = self.doc
        if self.section == "Profiles":
            base = ("profiles",)
            key = row
            workers = tuple(self.worker_paths())
            specs = [Field("name"), Field("model"), Field("effort", choices=EFFORTS),
                     choice("worker", "codex" if "codex" in workers else workers[0], workers)]
        elif self.section == "Tests":
            base = ("projects", self.scope, "tests")
            key = len(doc.get(base) or []) if add else int(row)
            specs = TEST_FIELDS
        else:
            base = ("routing", "rules")
            key = len(doc.get(base) or []) if add else int(row)
            profiles = tuple(doc.get(("profiles",), {}))
            specs = [Field("tags", [], "lines"), choice("use", profiles[0] if profiles else "", profiles)]
        prefix = (*base, key)
        values = {f.key: doc.get(f.path(prefix), f.default) for f in specs}
        if self.section == "Profiles":
            values["name"] = row
        if action == "entry-remove":
            if self.section == "Profiles" and self.block_reference(row):
                return
            doc.remove(prefix)
            self.section_paths[base] = self.section
            self.populate_entries(table)
            self.validate_form()
            return

        def apply(edited: dict[str, Any] | None) -> None:
            if edited is None:
                return
            target = prefix
            if base == ("profiles",):
                name = edited.pop("name")
                if name != row and name in doc.get(base):
                    self.message(f"Profile {name} already exists")
                    return
                if row and row != name:
                    if self.block_reference(row):
                        return
                    doc.set((*base, name), doc.get(prefix))
                    doc.remove(prefix)
                target = (*base, name)
            elif add:
                if doc.get(base) is None:
                    doc.set(base, [{}])
                else:
                    doc.get(base).append({})
            for f in specs:
                if f.key in edited and (add or edited[f.key] != values[f.key]):
                    path = f.path(target)
                    if f.key in ("model", "effort") and edited[f.key] is None:
                        if doc.get(path) is not None:
                            doc.remove(path)
                        continue
                    default = f.default if f.key not in ("worker", "use") else None
                    doc.set(path, edited[f.key], default)
            self.section_paths[base] = self.section
            self.populate_entries(table)
            self.validate_form()

        dirty = {f.key for f in specs if any(f.path(prefix)[:len(p)] == p for p in doc.changed_paths)}
        self.app.push_screen(EntryDialog(("Add" if add else "Edit") + " · " + self.section, specs, values, dirty),
                             apply)

    def block_reference(self, name: str) -> bool:
        doc = self.doc
        profiles = doc.get(("profiles",), {})
        default = "default" if "default" in profiles else next(iter(profiles), "")
        reason = ""
        if name == doc.get(("routing", "default"), default):
            reason = "routing.default"
        elif name in doc.get(("routing", "escalate", "ladder"), []):
            reason = "routing.escalate.ladder"
        elif name == doc.get(("roles", "reviewer", "profile")):
            reason = "roles.reviewer.profile"
        else:
            for i, rule in enumerate(doc.get(("routing", "rules"), [])):
                if rule["use"] == name:
                    reason = f"routing.rules[{i}].use"
                    break
        if reason:
            self.message(f"Profile {name} is referenced by {reason}")
        return bool(reason)

    def tick(self) -> None:
        if not self.display or not self.doc:
            return
        try:
            changed = self.doc.changed_on_disk()
        except OSError as exc:
            self.message(str(exc))
            changed = True
        self.update_setup_button()
        if changed and not self.conflict:
            self.conflict = True
            self.query_one("#conflict-line").display = True
            self.query_one("#settings-save").disabled = True
        if self.abort_event and self.section == "Doctor":
            elapsed = monotonic() - self.started
            for status in self.query("#doctor-state").results(Static):
                status.update(f"{SPINNER[int(elapsed * 2) % len(SPINNER)]} Doctor · {self.running_project} · {elapsed:.0f}s")

    def update_setup_button(self) -> None:
        button = self.query_one("#settings-setup", Button)
        button.display = bool(self.scope and is_home_config(self.config.path))
        if self.scope and button.display:
            try:
                directory = onboarding.setup_directory(self.config, self.config.project(self.scope))
                pending = (directory / "proposal.yaml").is_file()
            except (ConfigError, OSError) as exc:
                self.message(str(exc))
                pending = False
            button.label = "Review proposal" if pending else "Review setup"
            button.disabled = self.abort_event is not None

    def review_setup(self) -> None:
        if not self.scope or not self.doc or self.abort_event:
            return
        if self.doc.changed_paths:
            self.message("Save or discard pending settings edits before reviewing setup.")
            return
        try:
            review = onboarding.review(self.config.path, self.scope)
        except (ConfigError, OSError) as exc:
            self.message(str(exc))
            return

        def approve(confirmed: bool | None) -> None:
            if not confirmed:
                return
            try:
                if not review.apply():
                    self.review_setup()
                    return
                self.section = "Doctor"
                self.reports.pop(review.project.name, None)
                self.app._reload_config()
                self.reload()
                self.call_after_refresh(self.start_doctor, True)
                if read_state(self.server_dir):
                    self.restart_dir = self.server_dir
                    self.hints()
            except (ConfigError, OSError) as exc:
                self.message(str(exc))

        self.app.push_screen(ConfigDiffDialog(review.summary, heading="Review project setup",
                                              confirm="Approve and run doctor"), approve)

    def review(self) -> None:
        self.tick()
        if not self.doc or self.conflict or self.errors or not self.doc.changed_paths:
            return
        doc = self.doc
        text = doc.render()
        try:
            edits = onboarding.reviewed_edits(doc, text)
        except (ConfigError, OSError) as exc:
            self.message(str(exc))
            return
        message = "orch settings: " + ", ".join(".".join(map(str, p)) for p in self.doc.changed_paths[:6])

        def save(confirmed: bool | None) -> None:
            if not confirmed:
                return
            try:
                doc.save(text, backup_dir=self.config.server.data_dir / "backups")
                edits.approve()
                for project in edits.projects:
                    self.reports.pop(project.name, None)
                if edits.projects:
                    self.app._reload_config()
            except (ConfigError, OSError) as exc:
                self.message(str(exc))
                self.tick()
                return
            self.section_paths.clear()
            self.redraw()
            self.message(f"Saved {self.doc.path.name}")
            self.commit_message = message
            try:
                if read_state(self.server_dir):
                    self.restart_dir = self.server_dir
                status = git_status(self.doc.path)
                self.commit_needed = bool(status and status["dirty"])
                if self.commit_needed and self.query_one("#commit-after-save", Switch).value:
                    self.do_commit(message)
            except (OSError, ConfigError) as exc:
                self.message(f"Saved · {exc}")
            self.hints()
        self.app.push_screen(ConfigDiffDialog(edits.diff), save)

    def hints(self) -> None:
        hints = []
        if self.restart_dir:
            hints.append(("settings_restart", "Server uses the old config — press R to restart it"))
        if self.commit_needed:
            hints.append(("settings_commit", "Planning repo: orch.yaml has uncommitted changes — press C to commit"))
        self.query_one("#settings-hints", Static).update(key_hints(hints, separator="\n"))

    def commit_dialog(self) -> None:
        if self.commit_needed:
            self.app.push_screen(CommitDialog(self.commit_message), self.do_commit)

    def do_commit(self, message: str | None) -> None:
        if not message:
            return
        try:
            if self.doc.changed_on_disk():
                raise ConfigError("orch.yaml changed on disk — reload")
            commit(self.doc.path, message)
        except (OSError, ConfigError) as exc:
            self.message(str(exc))
        else:
            self.commit_needed = False
            self.message("Saved and committed " + self.doc.path.name)
        self.hints()

    @work(exclusive=True, group="settings-restart")
    async def restart_server(self) -> None:
        from orch.cli import _start_server, _stop_server
        if self.restart_dir is None:
            return
        try:
            config = load_config(self.config.path)
            if await asyncio.to_thread(_stop_server, self.restart_dir, 10.0):
                raise ConfigError("Server failed to stop")
            if await asyncio.to_thread(_start_server, config, config.server.host, config.server.port, 5.0):
                raise ConfigError("Server failed to start")
            self.server_dir = config.server.data_dir
            self.restart_dir = None
            self.message("Server restarted")
            self.hints()
            self.app.refresh_data()
        except (ConfigError, OSError) as exc:
            self.message(str(exc))

    def action_abort_doctor(self) -> None:
        if self.abort_event:
            self.abort_event.set()

    def start_doctor(self, build: bool) -> None:
        if self.abort_event or not self.scope:
            return
        self.abort_event = Event()
        self.running_project = self.scope
        self.started = monotonic()
        self.show_doctor()
        self.tick()
        self.diagnose(self.scope, build, self.abort_event)

    @work(group="settings-doctor")
    async def diagnose(self, name: str, build: bool, abort: Event) -> None:
        def run() -> tuple[DoctorReport, str]:
            config = load_config(self.config.path)
            report = run_doctor(config, name, build=build, abort=abort)
            project = config.project(name)
            capable = project.supports_sandbox_validation(report.capabilities)
            mode = "agent+verify" if capable else "orchestrator"
            keys = ("sandbox_checks",) if project.checks is not None else ("sandbox_build", "sandbox_tests")
            summary = "   ".join(f"{key}: {report.capabilities.get(key)}" for key in (*keys, "sandbox_write"))
            return report, f"{summary}\nvalidation: auto → {mode}"
        try:
            self.reports[name] = await asyncio.to_thread(run)
            self.message("Doctor aborted" if abort.is_set() else "Doctor finished")
        except Exception as exc:
            self.message(f"Doctor failed · {exc}")
        finally:
            self.abort_event = None
            if self.section == "Doctor" and self.is_attached:
                self.show_doctor()

    def show_doctor(self) -> None:
        for button in self.query("#doctor-full, #doctor-quick").results(Button):
            button.disabled = self.abort_event is not None
        self.query_one("#doctor-abort").disabled = self.abort_event is None
        self.query_one("#doctor-state", Static).update("")
        table = self.query_one("#doctor-report", DataTable)
        table.clear(columns=True)
        table.add_columns("Check", "Status")
        width = max(20, self.query_one(SettingsForm).size.width - 42)
        table.add_column("Detail", width=width)
        caps = self.query_one("#doctor-capabilities", Static)
        caps.update("")
        if self.scope in self.reports:
            report, summary = self.reports[self.scope]
            for check in sorted(report.checks, key=lambda c: c.status != "fail"):
                style = {"ok": "green", "fail": "red", "skip": "dim"}.get(check.status, "")
                table.add_row(Content(check.name), Content.styled(check.status, style), Content(check.detail), height=None)
            caps.update(summary)
