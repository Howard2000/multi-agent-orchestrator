"""Interactive task confirmations and viewer controls."""

import asyncio
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import Any, TYPE_CHECKING, cast

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, Select, SelectionList, Static

from orch import launch, ops
from orch.config import MERGE_METHODS
from orch.ops import ApprovalPreview, MergePreview
from orch.taskspec import TaskSpecError, parse_task
from orch.tui.data import ServerBackend
from orch.tui.view import GROUPS

if TYPE_CHECKING:
    from orch.tui.app import OrchApp


class Dialog(ModalScreen):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    Dialog { align: center middle; background: $background 70%; }
    Dialog > VerticalScroll {
        width: 66; max-width: 95%; height: auto; max-height: 95%;
        padding: 1 2; border: round $accent; background: $surface;
    }
    Dialog Button { margin-right: 1; }
    Dialog Horizontal { height: auto; margin-top: 1; }
    Dialog SelectionList { height: 8; }
    Dialog .heading { text-style: bold; color: $accent; margin-bottom: 1; }
    Dialog #preview { height: auto; max-height: 12; overflow-y: auto; }
    """

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#cancel")
    def cancel_button(self) -> None:
        self.action_cancel()


class ApproveDialog(Dialog):
    def __init__(self, preview: ApprovalPreview) -> None:
        super().__init__()
        self.preview = preview

    def compose(self) -> ComposeResult:
        p = self.preview
        with VerticalScroll():
            yield Label(f"Approve {p.id} · {p.title}", classes="heading", markup=False)
            default = " (project default)" if p.project_default else ""
            where = f"\nMerge runs in {p.merge_dir}" if p.merge_dir else ""
            yield Static(f"{p.branch} → {p.base_branch}{default} · {p.merge_method}{where}\n"
                         f"Rounds {p.rounds} · Review rounds {p.review_rounds}"
                         f" · Last verdict {p.last_review_verdict or '—'} · Tokens {p.tokens_billable}",
                         markup=False)
            yield Static(p.diffstat or "(no changes)", id="preview", markup=False)
            if p.findings:
                yield Static("Approval permits\n" + "\n".join(f"• {item.text}" for item in p.findings),
                             id="findings", markup=False)
            yield Checkbox("Merge into base", value=p.merge_ready, id="merge")
            yield Static(p.not_ready_reason or "", id="merge-warning", markup=False)
            yield Label(f"Type {p.id} to approve", markup=False)
            yield Input(id="confirm-id")
            with Horizontal():
                yield Button(self.button_label(p.merge_ready), id="approve", variant="primary", disabled=True)
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        self.query_one("#merge-warning").display = bool(self.preview.not_ready_reason)
        self.query_one(Input).focus()

    @staticmethod
    def button_label(merge: bool) -> str:
        return "Approve & merge" if merge else "Approve (no merge)"

    @on(Checkbox.Changed, "#merge")
    def merge_changed(self, event: Checkbox.Changed) -> None:
        self.query_one("#approve", Button).label = self.button_label(event.value)

    @on(Input.Changed)
    def validate_id(self, event: Input.Changed) -> None:
        self.query_one("#approve", Button).disabled = event.value != self.preview.id

    @on(Button.Pressed, "#approve")
    def confirm(self) -> None:
        if self.query_one(Input).value == self.preview.id:
            self.dismiss(self.query_one(Checkbox).value)


class MergeDialog(Dialog):
    def __init__(self, preview: MergePreview) -> None:
        super().__init__()
        self.preview = preview

    def compose(self) -> ComposeResult:
        p = self.preview
        with VerticalScroll():
            yield Label(f"Merge {p.id}", classes="heading", markup=False)
            yield Static(f"{p.branch} → {p.base_branch}\nMerge runs in {p.merge_dir} "
                         f"(on {p.current_branch or 'detached HEAD'})", markup=False)
            if p.not_ready_reason:
                yield Static(p.not_ready_reason, markup=False)
            yield Static(p.diffstat or "(no changes)", id="preview", markup=False)
            yield Label("Merge method")
            yield Select([(m, m) for m in MERGE_METHODS], value=p.merge_method, allow_blank=False, id="method")
            yield Label(f"Type {p.id} to merge", markup=False)
            yield Input(id="confirm-id")
            with Horizontal():
                yield Button("Merge", id="merge", variant="primary", disabled=True)
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    @on(Input.Changed)
    def validate_id(self, event: Input.Changed) -> None:
        self.query_one("#merge", Button).disabled = event.value != self.preview.id

    @on(Button.Pressed, "#merge")
    def confirm(self) -> None:
        if self.query_one(Input).value == self.preview.id:
            self.dismiss(self.query_one(Select).value)


class TaskDialog(Dialog):
    def __init__(self, action: str, target: str, profiles: list[str], specs: list[Path] | None = None) -> None:
        super().__init__()
        self.operation = action
        self.target = target
        self.profiles = profiles
        self.specs = specs or []

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Label(f"{self.operation.title()} · {self.target}", classes="heading", markup=False)
            if self.operation == "submit":
                yield Select([(p.name, str(p)) for p in self.specs], prompt="Choose a task spec", id="spec")
                yield Label("Base branch")
                yield Input(cast("OrchApp", self.app).config.project(self.target).base_branch, id="base-branch")
            if self.operation == "reopen":
                yield Input(placeholder="Reason for reopening", id="reason")
            if self.operation != "abort":
                default = "Keep current profile" if self.operation == "reopen" else "Use task profile"
                yield Select([(default, ""), *((p, p) for p in self.profiles)], value="",
                             allow_blank=False, id="profile")
            if self.operation == "submit":
                yield Checkbox("Ignore dependencies", id="ignore-deps")
                yield Static("", id="submit-error", markup=False)
            if self.operation == "abort":
                yield Static("Abort this task?")
            with Horizontal():
                yield Button("Yes, abort" if self.operation == "abort" else self.operation.title(),
                             id="confirm", disabled=self.operation == "submit", variant="primary")
                yield Button("No" if self.operation == "abort" else "Cancel", id="cancel")

    @on(Select.Changed, "#spec")
    def select_spec(self, event: Select.Changed) -> None:
        confirm = self.query_one("#confirm", Button)
        confirm.disabled = event.value is Select.NULL
        error = self.query_one("#submit-error", Static)
        error.update("")
        if not confirm.disabled:
            try:
                spec = parse_task(Path(str(event.value)))
            except TaskSpecError as exc:
                error.update(str(exc))
                confirm.disabled = True
                return
            project = cast("OrchApp", self.app).config.project(spec.project)
            self.query_one("#base-branch", Input).value = spec.base_branch or project.base_branch

    def submit(self, fields: dict[str, Any]) -> dict[str, Any]:
        backend = cast("OrchApp", self.app).backend
        if isinstance(backend, ServerBackend):
            return backend._request("tasks", {**fields, "spec": str(fields["spec"].resolve())})
        return asdict(ops.submit(backend.config, backend.store, fields["spec"], profile=fields["profile"],
                                 base_branch=fields["base_branch"], ignore_deps=fields["ignore_deps"],
                                 launch=partial(launch.launch_driver, backend.config), by="tui"))

    @on(Button.Pressed, "#confirm")
    async def confirm(self) -> None:
        fields: dict[str, Any] = {}
        if self.operation != "abort":
            fields["profile"] = self.query_one("#profile", Select).value or None
        if self.operation == "submit":
            fields["spec"] = Path(str(self.query_one("#spec", Select).value))
            fields["ignore_deps"] = self.query_one(Checkbox).value
            fields["base_branch"] = self.query_one("#base-branch", Input).value
            app = cast("OrchApp", self.app)
            confirm = self.query_one("#confirm", Button)
            confirm.disabled = True
            try:
                result = await asyncio.to_thread(self.submit, fields)
            except Exception as exc:
                self.query_one("#submit-error", Static).update(str(exc))
                confirm.disabled = False
                return
            self.dismiss(None)
            app.status(f"{result['id']} · {result['state']}")
            app.refresh_data()
            return
        if self.operation == "reopen":
            fields["reason"] = self.query_one(Input).value
        self.dismiss(fields)


class ProjectDialog(Dialog):
    def __init__(self, projects: list[str]) -> None:
        super().__init__()
        self.projects = projects

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Label("Submit · Choose project", classes="heading")
            yield Select([(p, p) for p in self.projects], allow_blank=False)
            with Horizontal():
                yield Button("Continue", id="confirm", variant="primary")
                yield Button("Cancel", id="cancel")

    @on(Button.Pressed, "#confirm")
    def confirm(self) -> None:
        self.dismiss(self.query_one(Select).value)


class GroupsDialog(Dialog):
    def __init__(self, groups: list[str]) -> None:
        super().__init__()
        self.groups = groups

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Label("State groups", classes="heading")
            yield SelectionList(*[(g.title(), g, g in self.groups) for g in GROUPS])
            with Horizontal():
                yield Button("Apply", id="confirm", variant="primary")
                yield Button("Cancel", id="cancel")

    @on(Button.Pressed, "#confirm")
    def confirm(self) -> None:
        self.dismiss(self.query_one(SelectionList).selected)


HELP_KEYS: list[tuple[str, str]] = [
    ("p / 1–9", "Next project / jump to tab"),
    ("/", "Filter by task id or title"),
    ("Enter / Esc", "Leave filter"),
    ("f", "Choose state groups"),
    ("h", "Show or hide completed tasks"),
    ("o", "Cycle sort order"),
    ("v / A", "Toggle animation"),
    ("g", "Switch Tasks / Gantt view"),
    ("w", "Open Agents view"),
    ("u", "Open Autopilot view"),
    (",", "Open Settings"),
    ("b", "Show or hide the task list"),
    ("+ / =", "Gantt: zoom in"),
    ("-", "Gantt: zoom out"),
    ("← / →", "Gantt: pan earlier / later"),
    ("Home", "Gantt: fit"),
    ("Enter", "Gantt / Agents: open the selected task"),
    ("l", "Agents: open the selected task log"),
    ("[ / ]", "Previous / next task"),
    ("t", "Events page: filter by type"),
    ("↓ / Enter", "Focus detail page content"),
    ("j / k", "Next / previous file on detail pages"),
    ("↑ / ↓", "Select task"),
    ("Tab", "Next control / switch narrow pane"),
    ("← / →", "Change focused tab"),
    ("s", "Tasks: submit a task spec"),
    ("x", "Abort task"),
    ("r", "Tasks: reopen failed task"),
    ("a", "Tasks: approve task"),
    ("m", "Merge approved task"),
    ("S", "Start server"),
    ("s", "Autopilot: Stop the selected run"),
    ("r", "Autopilot: Start or Resume the selected run"),
    ("a", "Autopilot: Accept the selected run"),
    ("n", "Settings (All): add project"),
    ("R", "Settings: restart server"),
    ("C", "Settings: commit config"),
    ("Ctrl+S", "Settings: review & save"),
    ("Ctrl+Z", "Settings: discard edits"),
    ("Esc", "Settings: abort the running doctor"),
    ("?", "Open help"),
    ("Esc", "Close dialog"),
    ("q", "Quit"),
]


class HelpDialog(Dialog):
    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Label("Keyboard shortcuts", classes="heading")
            rows = [f"{keys:<12}{description}" for keys, description in HELP_KEYS]
            rows.append("Click a key hint in the bottom bars to run it.")
            yield Static("\n".join(rows), markup=False)
            yield Button("Close", id="cancel")


class ConfigDiffDialog(Dialog):
    DEFAULT_CSS = """
    ConfigDiffDialog > VerticalScroll { width: 100; height: 85%; }
    #diff-scroll { height: 1fr; }
    """

    def __init__(self, diff: str, *, heading: str = "Review configuration changes", confirm: str = "Save") -> None:
        super().__init__()
        self.diff = diff
        self.heading = heading
        self.confirm_label = confirm

    def compose(self) -> ComposeResult:
        from textual.content import Content
        lines = []
        for line in self.diff.splitlines():
            style = ("bold" if line.startswith(("+++", "---")) else "cyan" if line.startswith("@@")
                     else "green" if line.startswith("+") else "red" if line.startswith("-") else "")
            lines.append(Content.styled(line, style))
        with VerticalScroll():
            yield Label(self.heading, classes="heading")
            with VerticalScroll(id="diff-scroll"):
                yield Static(Content("\n").join(lines), id="settings-diff")
            with Horizontal():
                yield Button(self.confirm_label, id="confirm", variant="primary")
                yield Button("Cancel", id="cancel")

    @on(Button.Pressed, "#confirm")
    def confirm(self) -> None:
        self.dismiss(True)


class CommitDialog(Dialog):
    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Label("Commit configuration file", classes="heading")
            yield Input(self.message, id="commit-message")
            with Horizontal():
                yield Button("Commit", id="confirm", variant="primary")
                yield Button("Cancel", id="cancel")

    @on(Button.Pressed, "#confirm")
    def confirm(self) -> None:
        if message := self.query_one(Input).value.strip():
            self.dismiss(message)
