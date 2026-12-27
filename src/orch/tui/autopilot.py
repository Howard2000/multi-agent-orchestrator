"""Milestone monitoring and local human confirmation screens."""

from pathlib import Path
from typing import TYPE_CHECKING, cast

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.widgets import Button, Checkbox, DataTable, Input, Label, Static

from orch import autopilot, open_issues
from orch.autopilot_help import TaskExplanation, explain
from orch.store import StoreError, TaskStore
from orch.tui.data import Row
from orch.tui.dialogs import Dialog
from orch.tui.view import Lights, StatusTable, light
from orch.web import api

if TYPE_CHECKING:
    from orch.tui.app import OrchApp


def _status(run: Row) -> str:
    return "dead" if run.get("dead") and run["status"] in {"running", "stopping"} else run["status"]


def _signal(run: Row, lights: Lights, tasks: dict[str, Row]) -> Content:
    status = _status(run)
    if status in {"running", "stopping"}:
        current = tasks.get(run.get("current_task") or "")
        return lights.cell(current or {"state": "preparing"})
    if status == "dead":
        return lights.cell({"state": "preparing", "driver_dead": True})
    if status in {"completed", "accepted"}:
        symbol = "v" if lights.glyphs == "ascii" else "✓"
        return Content.styled(symbol, "dim green" if status == "accepted" else "green")
    if status in {"planned", "closed"}:
        return Content.styled("o" if lights.glyphs == "ascii" else "○", "dim")
    reason = (run.get("stop_reason") or "").partition(":")[0]
    if status == "stopped" and reason in {"budget", "task_over_budget", "blocked", "review_rounds", "parked",
                                          "integration_conflict", "awaiting_review", "awaiting_human",
                                          "stop_requested", "interrupted", "foreign_state"}:
        return lights.cell({"state": "awaiting_human"})
    return lights.cell({"state": "failed"})


def _amount(value: int | float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.3g}M"
    if value >= 1_000:
        return f"{value / 1_000:.3g}k"
    return f"{value:g}"


def budget_lines(run: Row) -> list[str]:
    counters, usage, budgets = (run.get(k, {}) for k in ("counters", "usage", "budgets"))
    rows = [
        ("tasks", counters.get("tasks_submitted", 0), "max_tasks"),
        ("worker", usage.get("worker_tokens", 0), "worker_token_budget"),
        ("planner", usage.get("planner_tokens", 0), "planner_token_budget"),
        ("planner USD", usage.get("planner_cost_usd", 0), "planner_cost_budget_usd"),
        ("failures", counters.get("failures", 0), "max_failures"),
    ]
    lines = []
    for label, used, key in rows:
        limit = budgets.get(key)
        if limit is None:
            lines.append(f"{label} {_amount(used)} / unlimited")
        else:
            filled = min(10, round(10 * used / limit)) if limit else 10
            lines.append(f"{label} {_amount(used)} / {_amount(limit)}  " + "▓" * filled + "░" * (10 - filled))
    return lines


def _explanation_lines(entry: TaskExplanation) -> list[Content]:
    lines = [Content(f"\n{entry.summary}")]
    if entry.log:
        lines.append(Content(f"\nLog: {entry.log}"))
    for suggestion in entry.commands:
        prefix = "[human only] " if suggestion.human_only else ""
        lines.append(Content(f"\n{prefix}{suggestion.command}"))
    return lines


class AutopilotView(Horizontal):
    DEFAULT_CSS = """
    #autopilot-runs { width: 1fr; border-right: solid $panel; }
    #run-scroll { width: 1fr; padding: 0 1; }
    #run-detail { height: auto; }
    """

    def __init__(self) -> None:
        super().__init__(id="autopilot-view")
        self.rows: list[Row] = []
        self.tasks: dict[str, Row] = {}
        self.busy_projects: set[str] = set()

    def compose(self) -> ComposeResult:
        yield StatusTable("autopilot-runs")
        with VerticalScroll(id="run-scroll"):
            yield Static("No milestone selected", id="run-detail", markup=False)

    def on_mount(self) -> None:
        self.table = self.query_one(StatusTable)
        self.table.add_status_columns()
        self.table.add_columns("Project", "Milestone", "Status", "Merged / total", "Updated")

    @property
    def selected(self) -> Row | None:
        index = self.table.cursor_row
        return self.rows[index] if 0 <= index < len(self.rows) else None

    def actions(self) -> dict[str, str]:
        run = self.selected
        if not run:
            return {}
        status = _status(run)
        actions = {}
        if status == "running":
            actions["run_stop"] = "s Stop"
        if run["project"] not in self.busy_projects and status in {"planned", "stopped", "dead"}:
            actions["run_launch"] = "r Start" if status == "planned" else "r Resume"
        if run.get("registered") and status in {"planned", "completed", "stopped", "dead"}:
            actions["run_accept"] = "a Accept"
        return actions

    def set_runs(self, runs: list[Row], project: str, lights: Lights, tasks: list[Row]) -> None:
        self.tasks = {task["id"]: task for task in tasks}
        self.busy_projects = {r["project"] for r in runs if _status(r) in {"running", "stopping"}}
        rows = [r for r in runs if not project or r["project"] == project]
        if rows == self.rows:
            self.update_lights(lights)
            return
        previous = self.selected
        self.table.clear()
        self.rows = rows
        for index, row in enumerate(rows):
            key = row["project"], row["milestone"]
            total = len(row.get("plan_items", []))
            count = row.get("merged_count", row.get("counters", {}).get("tasks_merged", 0))
            self.table.add_row(self.table.bar(index), _signal(row, lights, self.tasks), *map(Content, key),
                               _status(row), f"{count}/{total}", row.get("updated", "—"), key=str(index))
            if previous and key == (previous["project"], previous["milestone"]):
                self.table.move_cursor(row=index)
        self.show_detail()

    def update_lights(self, lights: Lights) -> None:
        for index, row in enumerate(self.rows):
            self.table.update_light(str(index), _signal(row, lights, self.tasks))

    @on(DataTable.RowHighlighted, "#autopilot-runs")
    def show_detail(self) -> None:
        detail = self.query_one("#run-detail", Static)
        run = self.selected
        if not run:
            detail.update("No milestone selected")
            return
        if _status(run) == "error":
            detail.update(Content.assemble(f"{run['project']}\n", (f"Error: {run['error']}", "red")))
            return
        content = Content(f"{run['milestone']} · {run.get('title', run['milestone'])}\n{run['branch']}\n"
                          f"{_status(run)} · {run.get('stop_reason') or '—'}\n"
                          f"Current task: {run.get('current_task') or '—'}\n\n" + "\n".join(budget_lines(run)))
        lines = [content]
        if waiting := run.get("waiting"):
            lines.append(Content(f"\n\nWaiting for {waiting['reason']} until {waiting['until']} "
                                 f"(retry {waiting['attempt']})"))
        if _status(run) in {"stopped", "dead"} or run.get("parked"):
            explanation = explain(run, cast("OrchApp", self.app).store)
            for task_id, entry in explanation.parked.items():
                lines.append(Content.styled(f"\n\nParked: {task_id} ({run['parked'][task_id]})", "yellow"))
                lines.extend(_explanation_lines(entry))
            lines.append(Content("\n"))
            lines.extend(_explanation_lines(explanation))
        if error := run.get("error"):
            lines.append(Content.styled(f"\n\nWarning: {error}", "yellow"))
        lines.append(Content("\n\nMilestone items"))
        for item in run.get("plan_items", []):
            symbol, style = light(item, animation=False, glyphs=self.table.glyphs)
            lines.append(Content.assemble("\n", (symbol, style), f" {item['id']}  {item['state']}  {item['title']}"))
        lines.append(Content("\n\nRecent events"))
        for event in run.get("events", [])[-20:]:
            fields = " ".join(f"{k}={v}" for k, v in event.items()
                              if k not in {"ts", "step", "task", "type", "event_id"} and v is not None)
            lines.append(Content(f"\n{event.get('ts', '')}  {event.get('step', '')}  {fields}"))
        detail.update(Content("").join(lines))


class NotesDialog(Dialog):
    def __init__(self, task: str, directory: Path) -> None:
        super().__init__()
        self.task_id, self.directory = task, directory

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Label(self.task_id, classes="heading", markup=False)
            for name in ("planner_notes.md", "report.md"):
                path = self.directory / name
                try:
                    content = path.read_text(encoding="utf-8-sig", errors="replace")
                except OSError as exc:
                    content = str(exc) if path.exists() else "Unavailable"
                yield Static(f"{name}\n{content}", markup=False)
            yield Button("Close", id="cancel")


class MilestoneDialog(Dialog):
    DEFAULT_CSS = """
    MilestoneDialog > Vertical { width: 90%; height: 90%; padding: 1 2; border: round $accent; background: $surface; }
    #milestone-preview { height: 1fr; }
    #accepted-tasks { height: 8; }
    """

    def __init__(self, run: Row, store: TaskStore, preview: Row | None = None) -> None:
        super().__init__()
        self.run_row, self.store, self.preview = run, store, preview
        self.verb = "Accept" if preview is not None else "Start" if run["status"] == "planned" else "Resume"

    def compose(self) -> ComposeResult:
        run, view = self.run_row, self.preview
        with Vertical():
            yield Label(f"{self.verb} {run['project']}/{run['milestone']}", classes="heading", markup=False)
            with VerticalScroll(id="milestone-preview"):
                if view is None:
                    old = run.get("budgets") if self.verb == "Resume" else None
                    budgets = autopilot.budget_summary(cast("OrchApp", self.app).config, old)
                    yield Static(f"{run.get('title', '')}\n{run['branch']}\n{budgets}", markup=False)
                else:
                    yield Static(f"{view['branch']} → {view['base_branch']}  ·  {view['state']}", markup=False)
                    for task_id, reason in (view.get("run") or run).get("parked", {}).items():
                        yield Static(f"Parked: {task_id} ({reason})", markup=False)
                    if view.get("warning"):
                        yield Static(view["warning"], markup=False)
                    yield Static(open_issues.summary(view), markup=False)
                    if view["tasks"]:
                        yield Label("Merged tasks · Enter opens planner notes and report")
                        yield DataTable(id="accepted-tasks", cursor_type="row", show_row_labels=False)
                    commits = "\n".join(f"{c['sha'][:12]}  {c['subject']}" for c in view["commits"])
                    yield Static("Commits" + (" (newest 200)" if view["truncated"] else "") + "\n" + commits,
                                 markup=False)
                    yield Static(f"Files changed: {view['files_changed']}\n{view['diffstat']}", markup=False)
                    yield Static("Ready: " + ("yes" if view["ready"] else "no") +
                                 "".join("\nBlocked: " + reason for reason in view["blocking"]), markup=False)
                    if view["incomplete"]:
                        yield Static("Incomplete: " + ", ".join(view["incomplete"]), markup=False)
            if view and view["incomplete"]:
                yield Checkbox("Accept partial milestone", id="partial")
            yield Label(f"Type {run['milestone']} to confirm", markup=False)
            yield Input(id="confirm-id")
            with Horizontal():
                yield Button(self.verb, id="confirm", variant="primary", disabled=True)
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        if self.preview and self.preview["tasks"]:
            table = self.query_one("#accepted-tasks", DataTable)
            table.add_columns("Task", "Title", "Verdict", "Reviews", "Verified", "Tokens", "Commit", "Merge commit",
                              "Method", "By")
            for task in self.preview["tasks"]:
                cols = ("task", "title", "last_review_verdict", "review_rounds", "verified", "tokens_billable",
                        "commit", "merge_commit", "method", "by")
                row = dict(task, method=task.get("method") or "-", by=task.get("by") or "-")
                if origin := task.get("reused_from"):
                    row["verified"] = f"True (reused from {origin['task']}, round {origin['round']})"
                table.add_row(*(Content(str(row[k])) for k in cols), key=task["task"])
        self.query_one(Input).focus()

    @on(DataTable.RowSelected, "#accepted-tasks")
    def notes(self, event: DataTable.RowSelected) -> None:
        task = event.row_key.value
        if task and self.preview and any(t["task"] == task for t in self.preview["tasks"]):
            try:
                record = api.task_record(self.store, task)
            except (api.APIError, StoreError) as exc:
                self.notify(str(exc), severity="error")
                return
            self.app.push_screen(NotesDialog(task, record.dir))

    @on(Input.Changed)
    @on(Checkbox.Changed)
    def validate_confirmation(self) -> None:
        self.query_one("#confirm", Button).disabled = not self.confirmed()

    def confirmed(self) -> bool:
        if self.query_one(Input).value != self.run_row["milestone"]:
            return False
        return (self.preview is None or (not self.preview["blocking"] and
                (not self.preview["incomplete"] or self.query_one("#partial", Checkbox).value)))

    @on(Button.Pressed, "#confirm")
    def confirm(self) -> None:
        if self.confirmed():
            self.dismiss(bool(self.preview and self.preview["incomplete"]))
