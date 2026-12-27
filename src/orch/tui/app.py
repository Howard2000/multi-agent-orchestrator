"""Live task viewer and in-process human approval UI."""

import asyncio
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from time import monotonic
from http.client import HTTPException
from typing import Any

from rich.cells import cell_len
from textual import events, on, work
from textual.binding import Binding
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.widgets import DataTable, Input, OptionList, Static, Tab, Tabs
from textual.widgets.data_table import ColumnKey
from textual.content import Content

from orch import autopilot, integration, ops
from orch.web import api
from orch.config import Config, ConfigError, load_config
from orch.states import State, TERMINAL
from orch.store import TaskStore
from orch.tray import register_tui, take_tui_request, unregister_tui
from orch.tui.agents import AgentsView
from orch.tui.autopilot import AutopilotView, MilestoneDialog
from orch.tui.chart import ProjectChart
from orch.tui.data import LocalBackend, Row, ServerBackend, choose_backend
from orch.tui.detail import TaskPages
from orch.tui.dialogs import ApproveDialog, GroupsDialog, HelpDialog, MergeDialog, ProjectDialog, TaskDialog
from orch.tui.settings import SettingsView
from orch.tui.view import (
    SORTS, Lights, Mode, StatusTable, View, filter_tasks, heartbeat, key_hints, load_preferences, needs_me, overview,
    save_views, sort_tasks,
)


@dataclass
class Journal:
    cursor: int = 0
    events: list[Row] = field(default_factory=list)
    sessions: list[Row] | None = None
    sessions_through: int = 0

    def extend(self, after: int, batch: Row) -> None:
        # An SSE frame may arrive between starting a read and applying it.
        if batch["next"] > self.cursor:
            self.events.extend(batch["events"][self.cursor - after:])
            self.cursor = batch["next"]


class OrchApp(App[None]):
    TITLE = "orch"
    NAV_HINTS = (
        ("project", "p project"), ("gantt", "g tasks/gantt"), ("agents", "w agents"),
        ("autopilot", "u autopilot"), ("settings", ", settings"), ("help", "? help"), ("quit", "q quit"),
    )
    TASK_HINTS = (
        ("filter", "/ filter"), ("groups", "f state"), ("sort", "o sort"), ("sidebar", "b task list"),
    )
    CSS = """
    Screen { background: $background; }
    #header { height: 1; background: $primary-background; color: $text; text-style: bold; padding: 0 1; }
    #projects, #modes { height: 2; }
    #body { height: 1fr; layers: main drawer; }
    #left { width: 37; border-right: solid $panel; }
    #left, #right { layer: main; }
    #left.narrow { width: 100%; layer: drawer; background: $surface; }
    #right { width: 1fr; }
    #filter { height: 3; }
    #ordering, #actions, #status, #keys { height: auto; padding: 0 1; }
    #ordering, #keys { color: $text-muted; }
    #tasks { height: 1fr; }
    #selector { height: 1; padding: 0 1; }
    #gantt { height: 1fr; }
    #overview { padding: 1 2; height: auto; }
    #actions { background: $primary-background; text-style: bold; }
    #status { color: $warning; }
    """
    BINDINGS = [
        ("slash", "filter", "Filter"), ("escape", "task_focus", "Tasks"),
        ("f", "groups", "State groups"), ("h", "done", "Show done"), ("o", "sort", "Sort"),
        ("v,A", "animation", "Animation"), ("p", "project", "Next project"),
        *((str(n), f"jump({n - 1})", "Project") for n in range(1, 10)),
        ("s", "submit", "Submit"), ("x", "abort", "Abort"), ("r", "reopen", "Reopen"),
        ("a", "approve", "Approve"), ("S", "start_server", "Start server"),
        ("m", "merge", "Merge"), ("u", "autopilot", "Autopilot"),
        ("s", "run_stop", "Stop"), ("r", "run_launch", "Start/Resume"), ("a", "run_accept", "Accept"),
        Binding("escape", "doctor_abort", "Abort doctor", priority=True),
        ("comma", "settings", "Settings"), ("n", "settings_add_project", "Add project"),
        Binding("ctrl+s", "settings_save", "Review & save", priority=True),
        Binding("ctrl+z", "settings_discard", "Discard edits", priority=True),
        ("R", "settings_restart", "Restart server"), ("C", "settings_commit", "Commit config"),
        ("g", "gantt", "Gantt"), ("w", "agents", "Workers"), ("b", "sidebar", "Task list"),
        ("l", "agent_log", "Agent log"), ("t", "event_filter", "Filter events"),
        ("left_square_bracket", "move_task(-1)", "Previous task"),
        ("right_square_bracket", "move_task(1)", "Next task"),
        ("question_mark", "help", "Help"), ("q", "quit", "Quit"),
    ]

    def __init__(self, config: Config, store: TaskStore | None = None, *, project: str | None = None) -> None:
        super().__init__()
        self.config = config
        self.store = store or TaskStore(config.server.data_dir)
        self.backend = LocalBackend(config, self.store)
        self.projects = ["", *self.backend.projects()]
        self.state_path = config.server.data_dir / "tui-state.json"
        self.registry_path: Path | None = None
        previous, self.views, self.commit_after_save = load_preferences(self.state_path)
        if project is not None:
            config.project(project)
        self.project = project if project is not None else previous if previous in self.projects else ""
        self.tasks: list[Row] = []
        self.agents: list[Row] = []
        self.runs: list[Row] = []
        self.slot_data: Row = {"global": {"limit": config.limits.max_parallel_workers, "used": 0}, "projects": {}}
        self.server_info: Row | None = None
        self.last_tick_seen: float | None = None
        self.visible_tasks: list[Row] = []
        self.details: Row | None = None
        self.loading_detail: str | None = None
        self.detail_dirty = False
        self.frame = 0
        self.reading = False
        self.writing = False
        self.drawer = False
        self.live = False
        self.next_poll = 0.0
        self.live_refresh_pending = False
        self.rows_dirty = False
        self.refresh_selected = False
        self.last_list_read = 0.0
        self.journals: dict[str, Journal] = {}
        self.selected_id: str | None = None
        self.planned: Row | None = None
        self.opened_task: str | None = None
        self.populated = False
        self.read_warning = False
        self.list_project: str | None = None

    @property
    def view(self) -> View:
        return self.views.setdefault(self.project, View())

    @property
    def lights(self) -> Lights:
        return Lights(self.frame, self.view.animation, self.config.tui.glyphs)

    def compose(self) -> ComposeResult:
        yield Static("orch", id="header", markup=False)
        yield Tabs(*(Tab(Content(f"{p or 'All'} 0"), id=f"project-{i}") for i, p in enumerate(self.projects)),
                   active=f"project-{self.projects.index(self.project)}", id="projects")
        yield Tabs(Tab("Tasks", id="mode-tasks"), Tab("Gantt", id="mode-gantt"),
                   Tab(f"Agents 0/{self.slot_data['global']['limit']}", id="mode-agents"),
                   Tab("Autopilot", id="mode-autopilot"), Tab("Settings", id="mode-settings"), active="mode-" + self.view.mode, id="modes")
        yield Static(id="selector", markup=False)
        with Horizontal(id="body"):
            with Vertical(id="left"):
                yield Input(value=self.view.text, placeholder="/ filter by id or title", id="filter")
                yield Static(id="ordering", markup=False)
                yield StatusTable("tasks", show_header=False)
            with Vertical(id="right"):
                yield TaskPages()
                yield ProjectChart()
                yield AgentsView()
                yield AutopilotView()
                yield SettingsView(self.config)
        yield Static(id="actions", markup=False)
        yield Static(id="status", markup=False)
        yield Static(id="keys", markup=False)

    def on_mount(self) -> None:
        self.main_screen = self.screen
        try:
            self.registry_path = register_tui(self.config)
        except OSError as exc:
            self.log.error(f"Cannot register TUI: {exc}")
        self.table = self.query_one("#tasks", StatusTable)
        self.header_widget = self.query_one("#header", Static)
        self.selector = self.query_one("#selector", Static)
        self.task_pages = self.query_one(TaskPages)
        for table in self.query(StatusTable):
            table.glyphs = self.config.tui.glyphs
        self.agent_panel = self.query_one(AgentsView)
        self.run_panel = self.query_one(AutopilotView)
        self.table.add_status_columns()
        self.table.add_column("Task", key="task")
        self._layout_panes()
        self.main_screen.query_one("#tasks" if self.view.mode == "tasks" and self.view.sidebar
                                   and self.size.width >= 100 else self._view_target()).focus()
        self.refresh_data()
        self.set_interval(0.5, self._due_poll)
        self.set_interval(0.25, self._header_status)
        self.set_interval(0.1, self.advance_spinners)

    def save_preferences(self) -> None:
        save_views(self.state_path, self.project, self.views, commit_after_save=self.commit_after_save)

    def on_unmount(self) -> None:
        if self.registry_path:
            unregister_tui(self.registry_path)
        if isinstance(self.backend, ServerBackend):
            self.backend.stop_stream()
        try:
            self.save_preferences()
        except OSError as exc:
            self.log.error(f"{self.state_path}: {exc}")

    def on_resize(self, event: events.Resize) -> None:
        if hasattr(self, "table"):
            self.call_later(self._layout_panes)

    def _layout_panes(self) -> None:
        narrow = self.size.width < 100
        tiny = self.size.width < 60
        chart = self.view.mode == "gantt" and not tiny
        agents = self.view.mode == "agents"
        screen = self.main_screen
        settings = self.view.mode == "settings"
        runs = self.view.mode == "autopilot"
        self.run_panel.display = runs
        panel = screen.query_one(SettingsView)
        panel.display = settings
        if settings:
            panel.open_scope(self.project)
        screen.query_one("#actions").display = not settings
        left = screen.query_one("#left")
        left.set_class(narrow, "narrow")
        left.display = not runs and ((not tiny and self.drawer) or ((not narrow or agents) and self.view.sidebar))
        screen.query_one("#projects").display = not narrow
        modes = screen.query_one("#modes", Tabs)
        modes.display = not tiny
        wanted = "mode-" + self.view.mode
        if modes.active != wanted:
            modes.active = wanted
        screen.query_one("#selector").display = narrow and not tiny and not agents and not settings and not runs
        screen.query_one("#header").display = not tiny
        keys = screen.query_one("#keys", Static)
        keys.display = not tiny and not settings
        keys.update(key_hints(self.NAV_HINTS if runs else self.TASK_HINTS + self.NAV_HINTS))
        screen.query_one("#pages").display = not tiny
        screen.query_one(ProjectChart).display = chart
        self.agent_panel.display = agents
        screen.query_one(TaskPages).display = not chart and not agents and not settings and not runs
        if runs:
            self.run_panel.set_runs(self.runs, self.project, self.lights, self.tasks)
            self._actions()
        if agents or runs:
            self.next_poll = min(self.next_poll, monotonic() + 2)
        self._header()
        self._update_agents()
        self._overview()

    def _view_target(self) -> str:
        if self.view.mode == "autopilot":
            return "#autopilot-runs"
        if self.view.mode == "settings":
            return "#settings-sections"
        if self.view.mode == "agents":
            if self.size.width < 100 and self.main_screen.query_one("#left").display:
                return "#tasks"
            return "#agents" if self.agent_panel.rows else "#agent-info"
        if self.size.width < 60:
            return "#page-scroll"
        return "#gantt" if self.view.mode == "gantt" else "#pages"

    def on_key(self, event: events.Key) -> None:
        if self.screen is not self.main_screen:
            return
        if event.key == "tab" and self.view.mode not in {"settings", "autopilot"} and 60 <= self.size.width < 100:
            if self.view.mode == "agents":
                self.action_sidebar()
            else:
                self.drawer = not self.drawer
                self._layout_panes()
                self.main_screen.query_one("#tasks" if self.drawer else self._view_target()).focus()
            event.prevent_default()
            event.stop()

    def _due_poll(self) -> None:
        if (monotonic() >= self.next_poll or
                (self.registry_path and self.registry_path.with_suffix(".request.json").exists())):
            self.refresh_data()

    def status(self, message: str) -> None:
        self.main_screen.query_one("#status", Static).update(message)

    def refresh_data(self) -> None:
        if not self.reading:
            self.next_poll = monotonic() + (15 if self.live and self.view.mode not in {"agents", "autopilot"} else 2)
            self.reading = True
            self._poll()

    @work
    async def _poll(self) -> None:
        read_runs = self.view.mode == "autopilot"
        tick_before_read = self.last_tick_seen

        def read(backend: LocalBackend) -> tuple[LocalBackend, list[Row], list[Row], Row, Row | None, list[Row]]:
            return (backend, backend.list_tasks(), backend.list_agents(), backend.slots(), backend.server(),
                    backend.autopilot_runs() if read_runs else [])

        def snapshot() -> tuple[LocalBackend, list[Row], list[Row], Row, Row | None, list[Row]]:
            backend = choose_backend(self.config, self.store)
            try:
                return read(backend)
            except (OSError, HTTPException):
                if not isinstance(backend, ServerBackend):
                    raise
                return read(LocalBackend(self.config, self.store))
        try:
            backend, self.tasks, self.agents, self.slot_data, info, runs = await asyncio.to_thread(snapshot)
            if read_runs:
                self.runs = runs
            if not self.table.is_attached:
                return
            old = self.backend
            if getattr(old, "state", None) != getattr(backend, "state", None):
                if isinstance(old, ServerBackend):
                    old.stop_stream()
                backend.config = self.config
                self.backend = backend
                self.last_tick_seen = None
                self.live = False
                self.next_poll = monotonic() + 2
                if isinstance(backend, ServerBackend):
                    self._listen(backend)
            elif info is not None and self.server_info is not None:
                count, previous = info.get("tick_count", 0), self.server_info.get("tick_count", 0)
                if count < previous and self.last_tick_seen != tick_before_read:
                    # The stream may have delivered a newer tick while the snapshot was in flight.
                    info = self.server_info
                elif count != previous:
                    self.last_tick_seen = monotonic()
            self.server_info = info
            if self.view.mode == "gantt" and self.size.width >= 60:
                self.main_screen.query_one(ProjectChart).load(self.backend, self.project)
            if self.view.mode == "autopilot":
                self.run_panel.set_runs(self.runs, self.project, self.lights, self.tasks)
            self.populated = True
            requested_task = None
            if self.registry_path and (request := take_tui_request(self.registry_path)):
                project, task_id = request
                if project in self.projects:
                    self.action_jump(self.projects.index(project))
                    self._switch_project(project)
                    self._set_mode("tasks")
                    requested_task = task_id
            self._header()
            self._update_agents()
            self._rows(refresh_detail=True, requested_task=requested_task)
            if self.read_warning:
                self.status("")
                self.read_warning = False
        except Exception as exc:
            self.read_warning = True
            self.status(f"Refresh failed · {exc}")
        finally:
            self.reading = False
            if not read_runs and self.view.mode == "autopilot" and self.table.is_attached:
                self.refresh_data()

    @work(group="stream", exclusive=True)
    async def _listen(self, backend: ServerBackend) -> None:
        loop = asyncio.get_running_loop()

        def consume() -> None:
            for kind, data in backend.stream(backend.last_token):
                loop.call_soon_threadsafe(self._frame, backend, kind, data)

        failures = 0
        while backend is self.backend:
            try:
                await asyncio.to_thread(consume)
            except (OSError, HTTPException, ValueError, api.APIError):
                pass
            if backend is not self.backend or not self.is_running:
                return
            if self.live:
                failures = 0
            self.live = False
            self.next_poll = monotonic() + 2
            self._header()
            await asyncio.sleep((1, 2, 5)[min(failures, 2)])
            failures += 1

    def _frame(self, backend: ServerBackend, kind: str, data: Row) -> None:
        if backend is not self.backend or not self.is_running or not self.main_screen.is_attached:
            return
        if kind == "ready":
            self.live = True
            self.next_poll = monotonic() + (2 if self.view.mode in {"agents", "autopilot"} else 15)
            self._header()
            self.refresh_selected = True  # Close the snapshot-to-subscription gap.
        elif kind == "tick":
            self.last_tick_seen = monotonic()
            if self.server_info is not None:
                self.server_info.update(data)
            self._header_status()
            return
        elif kind == "task-event":
            journal = self.journals.get(data["task"])
            if journal is not None and data["line"] == journal.cursor + 1:
                journal.events.append(data["event"])
                journal.cursor = data["line"]
            if data["task"] == self.selected_id:
                self.refresh_selected = True
        else:
            return
        self.rows_dirty = True
        self._schedule_live_rows()

    def _schedule_live_rows(self) -> None:
        if not self.live_refresh_pending:
            self.live_refresh_pending = True
            self.set_timer(max(0.05, 0.5 - (monotonic() - self.last_list_read)), self._live_rows)

    @work
    async def _live_rows(self) -> None:
        backend = self.backend
        self.rows_dirty = False
        selected = self.refresh_selected
        self.refresh_selected = False
        self.last_list_read = monotonic()
        try:
            rows, slots = await asyncio.to_thread(lambda: (backend.list_tasks(), backend.slots()))
            if backend is self.backend and self.table.is_attached:
                self.tasks = rows
                self.slot_data = slots
                if self.view.mode == "autopilot":
                    self.run_panel.set_runs(self.runs, self.project, self.lights, self.tasks)
                self._header()
                self._update_agents()
                self._rows(refresh_detail=selected)
                if self.view.mode == "gantt" and self.size.width >= 60:
                    self.main_screen.query_one(ProjectChart).load(backend, self.project)
        except Exception as exc:
            self.status(f"Cannot refresh tasks · {exc}")
        finally:
            self.live_refresh_pending = False
            if self.rows_dirty:
                self._schedule_live_rows()

    def _header(self) -> None:
        counts = Counter(task["project"] for task in self.tasks)
        for i, project in enumerate(self.projects):
            self.main_screen.query_one(f"#project-{i}", Tab).label = Content(
                f"{project or 'All'} {counts[project] if project else len(self.tasks)}")
        global_slots = self.slot_data["global"]
        label = Content(f"Agents {global_slots['used']}/{global_slots['limit']}")
        tab = self.main_screen.query_one("#mode-agents", Tab)
        if tab.label != label:
            tab.label = label
        self._header_status()

    def _header_status(self) -> None:
        header = self.header_widget
        screens = self.screen_stack
        if not header.is_attached or not screens or screens[-1] is not self.main_screen:
            return
        global_slots = self.slot_data["global"]
        project_slots = self.slot_data["projects"].get(self.project, global_slots)
        running, limit = project_slots["used"], global_slots["limit"]
        if project_slots["limit"] is not None:
            limit = min(project_slots["limit"], limit)
        glyphs = self.config.tui.glyphs
        age = monotonic() - self.last_tick_seen if self.last_tick_seen is not None else None
        symbol, style, label = heartbeat(self.server_info, now=datetime.now(timezone.utc), since_tick_s=age,
                                         animation=self.view.animation, glyphs=glyphs)
        connection = "" if self.server_info is None else (" live · " if self.live else " reconnecting · ")
        project_name = f"p {self.project or 'All'}    " if self.size.width < 100 else ""
        attention = "!" if glyphs == "ascii" else "◆"
        value = Content.assemble(f"orch    {project_name}server ", Content.styled(symbol, style),
                                 f"{connection or ' '}{label}    needs me "
                                 f"{attention}{sum(map(needs_me, self._project_tasks()))}    running {running}/{limit}")
        if not isinstance(header.content, Content) or not value.is_same(header.content):
            header.update(value, layout=False)

    def _project_tasks(self) -> list[Row]:
        return [t for t in self.tasks if not self.project or t["project"] == self.project]

    def _update_agents(self) -> None:
        if self.view.mode != "agents":
            return
        panel = self.agent_panel
        tasks = {task["id"]: task for task in self._project_tasks()}
        rows = [tasks.get(agent["task"], {}) | agent for agent in self.agents
                if not self.project or agent["project"] == self.project]
        waiting = [task for task in tasks.values() if task.get("waiting")]
        focus_changed = ((bool(panel.rows) != bool(rows))
                         and (panel.table.has_focus or panel.query_one("#agent-info").has_focus))
        sidebar_width = 37 if self.size.width >= 100 and self.main_screen.query_one("#left").display else 0
        panel.update_rows(rows, self.slot_data, self.project, waiting, self.lights,
                          self.size.width - sidebar_width - 1)
        if focus_changed:
            self.main_screen.query_one(self._view_target()).focus()
        self._actions()

    def _rows(self, *, refresh_detail: bool = False, requested_task: str | None = None) -> None:
        view = self.view
        rows = sort_tasks(filter_tasks(self._project_tasks(), view), view.sort)
        if self.opened_task:
            if any(t["id"] == self.opened_task for t in self.tasks):
                self.planned = None
            extra = next((t for t in self._project_tasks() if t["id"] == self.opened_task), self.planned)
            if extra and extra not in rows:
                rows.append(extra)
        ids = [t["id"] for t in rows]
        if requested_task in ids:
            view.selected = requested_task
        selected = view.selected if view.selected in ids else next(iter(ids), None)
        if rows != self.visible_tasks or self.list_project != self.project:
            cells = [[task["id"], task["state"], f"r{task['round']}" if task.get("round") else "-"]
                     + ([] if self.project else [task["project"]]) for task in rows]
            names = ["Task", "State", "Round"] + ([] if self.project else ["Project"])
            widths = [max((cell_len(row[i]) for row in cells), default=len(name)) for i, name in enumerate(names)]
            # Preserve the table (and its viewport) for updates that fit the
            # existing order and column widths.
            rebuild = (self.list_project != self.project or ids != [t["id"] for t in self.visible_tasks]
                       or any(self.table.columns[ColumnKey(n.lower())].width < w for n, w in zip(names, widths)))
            if rebuild:
                self.table.clear(columns=True)
                self.table.add_status_columns()
                for name, width in zip(names, widths):
                    self.table.add_column(name, key=name.lower(), width=width)
            lights = self.lights
            for index, (task, row) in enumerate(zip(rows, cells)):
                if not rebuild and task == self.visible_tasks[index]:
                    continue
                if rebuild:
                    self.table.add_row(self.table.bar(index), lights.cell(task), *map(Content, row), key=task["id"])
                else:
                    self.table.update_light(task["id"], lights.cell(task))
                    for column, value in zip(names, row):
                        if self.table.get_cell(task["id"], column.lower()) != value:
                            self.table.update_cell(task["id"], column.lower(), Content(value))
            self.list_project = self.project
            self.visible_tasks = rows
        if selected:
            self.table.move_cursor(row=ids.index(selected))
        self.main_screen.query_one("#ordering", Static).update(
            f"state: {', '.join(view.groups) or 'All'}   sort: {view.sort}")
        if self.populated:
            self._select(selected, refresh_detail)

    def _select(self, task_id: str | None, refresh_detail: bool = False) -> None:
        changed = self.selected_id != task_id
        if changed:
            self.selected_id = task_id
            if task_id != self.opened_task:
                self.opened_task = None
                self.planned = None
        self.view.selected = task_id
        cached_id = self.details["meta"]["id"] if self.details else None
        if task_id != cached_id:
            self.details = None
        if self.planned and self.planned["id"] == task_id:
            self.details = {"meta": self.planned, "events": [], "rounds": [], "reviews": [],
                            "report": None, "has_worktree": False, "depends_on": self.planned["depends_on"]}
        self._actions()
        self._overview()
        if self.planned and self.planned["id"] == task_id:
            return
        if task_id and (changed or refresh_detail or self.details is None):
            if self.loading_detail == task_id:
                self.detail_dirty |= refresh_detail
            else:
                self.detail_dirty = False
                self.loading_detail = task_id
                self._read_detail(task_id, self.backend)

    @work(group="detail", exclusive=True)
    async def _read_detail(self, task_id: str, backend: LocalBackend) -> None:
        try:
            journal = self.journals.setdefault(task_id, Journal())
            after = journal.cursor
            seen = len(journal.events)

            def session_event(event: Row) -> bool:
                return event.get("type") == "agent_turn" or (event.get("type") == "state" and event.get("restart") is True)

            sessions_dirty = journal.sessions is None or any(
                session_event(event) for event in journal.events[journal.sessions_through:])

            def snapshot() -> tuple[Row, Row, list[Row] | None]:
                detail = backend.task_detail(task_id, include_events=False)
                batch = backend.task_events(task_id, after=after)
                sessions = None
                if sessions_dirty or any(session_event(event) for event in batch["events"]):
                    sessions = backend.task_sessions(task_id)
                return detail, batch, sessions
            detail, batch, sessions = await asyncio.to_thread(snapshot)
        except Exception as exc:
            self.read_warning = True
            self.status(f"Cannot read {task_id} · {exc}")
            return
        finally:
            if self.loading_detail == task_id:
                self.loading_detail = None
        # The read runs in a thread; the app may have started shutting down meanwhile.
        if self.view.selected == task_id and self.is_running and self.main_screen.is_attached:
            journal.extend(after, batch)
            if sessions is not None:
                journal.sessions = sessions
            journal.sessions_through = min(len(journal.events), seen + len(batch["events"]))
            detail["events"] = journal.events
            detail["sessions"] = journal.sessions
            self.details = detail
            try:
                self._overview(refresh=True)
            except NoMatches:
                pass
            if self.detail_dirty:
                self.detail_dirty = False
                self.loading_detail = task_id
                self._read_detail(task_id, self.backend)

    @on(DataTable.RowHighlighted, "#tasks")
    def highlight(self, event: DataTable.RowHighlighted) -> None:
        row = self.table.cursor_row
        if row < len(self.visible_tasks) and event.row_key.value == self.visible_tasks[row]["id"]:
            if event.row_key.value != self.view.selected:
                self._select(event.row_key.value)

    @property
    def task(self) -> Row | None:  # type: ignore[override]
        return next((t for t in self.visible_tasks if t["id"] == self.view.selected), None)

    def _overview(self, *, refresh: bool = False) -> None:
        task = self.task
        pages = self.task_pages
        page = pages.query_one("#pages", Tabs).active or "page-overview"
        value = "Loading…" if task else "No task selected"
        pages.set_strip(task if page == "page-overview" else None, self.details, self.config)
        if task:
            self._selected_lights(task, self.table.get_cell(task["id"], "light"), self.lights)
            if self.planned and task["id"] == self.planned["id"]:
                value = f"{task['id']} · {task['title']}\n{task['project']} · Planned, awaiting submission"
            elif self.details and page == "page-overview":
                value = overview(self.config, task, self.details, self.tasks)
        else:
            self.selector.update("No task selected")
        pages.set_page(page.removeprefix("page-"), self.view.selected or "", self.details, self.backend, value, refresh)

    def _selected_lights(self, task: Row, cell: Content, lights: Lights) -> None:
        if self.selector.display:
            value = Content.assemble("◀ ", cell, f" {task['id']}  {task['state']} ▶")
            if not isinstance(self.selector.content, Content) or not value.is_same(self.selector.content):
                self.selector.update(value, layout=False)
        self.task_pages.update_light(task, cell, lights)

    def _refresh_lights(self) -> None:
        lights = self.lights
        if self.view.mode == "autopilot":
            self.run_panel.update_lights(lights)
        if self.view.mode == "agents":
            self.agent_panel.update_lights(lights)
        for task in self.visible_tasks:
            cell = lights.cell(task)
            self.table.update_light(task["id"], cell)
            if task["id"] == self.selected_id:
                self._selected_lights(task, cell, lights)

    def advance_spinners(self) -> None:
        if not self.view.animation or not self.table.is_attached:
            return
        screens = self.screen_stack
        if not screens or screens[-1] is not self.main_screen:
            return
        self.frame += 1
        self._refresh_lights()

    @on(Tabs.TabActivated, "#pages")
    def change_page(self) -> None:
        if hasattr(self, "main_screen"):
            self._overview()

    @on(Tabs.TabActivated, "#projects")
    def change_project(self, event: Tabs.TabActivated) -> None:
        assert event.tab.id is not None
        if event.tab.id != event.tabs.active:
            return
        project = self.projects[int(event.tab.id.removeprefix("project-"))]
        if project != self.project:
            mode = self.view.mode
            self._switch_project(project)
            if mode in {"settings", "autopilot"}:
                self.view.mode = mode
            self._header()
            self._rows(refresh_detail=True)
            self._layout_panes()
            if self.view.mode == "gantt":
                self.main_screen.query_one(ProjectChart).load(self.backend, project)
            if self.view.mode != "tasks":
                self.main_screen.query_one(self._view_target()).focus()

    def _switch_project(self, project: str) -> None:
        self.opened_task = None
        self.planned = None
        self.drawer = False
        self.project = project
        self.main_screen.query_one("#filter", Input).value = self.view.text

    @on(Tabs.TabActivated, "#modes")
    def change_mode(self, event: Tabs.TabActivated) -> None:
        if event.tab.id != event.tabs.active:
            return
        match event.tab.id:
            case "mode-tasks" if self.view.mode != "tasks":
                self._set_mode("tasks")
            case "mode-gantt" if self.view.mode != "gantt":
                self._set_mode("gantt")
            case "mode-settings" if self.view.mode != "settings":
                self._set_mode("settings")
            case "mode-autopilot" if self.view.mode != "autopilot":
                self._set_mode("autopilot")
            case "mode-agents" if self.view.mode != "agents":
                self._set_mode("agents")

    def action_sidebar(self) -> None:
        if self.size.width < 100 and self.view.mode != "agents":
            return
        view = self.view
        view.sidebar = not self.main_screen.query_one("#left").display
        self.drawer = False
        self._layout_panes()
        target = "#tasks" if view.sidebar else self._view_target()
        self.main_screen.query_one(target).focus()

    def action_gantt(self) -> None:
        if self.size.width < 60:
            return
        self._set_mode("tasks" if self.view.mode == "gantt" else "gantt")

    def action_doctor_abort(self) -> None:
        self.main_screen.query_one(SettingsView).action_abort_doctor()

    def action_settings(self) -> None:
        self._set_mode("settings")

    def action_settings_add_project(self) -> None:
        self.main_screen.query_one(SettingsView).add_project()

    def _reload_config(self, *, project_added: bool = False) -> bool:
        try:
            config = load_config(self.config.path)
        except ConfigError as exc:
            self.status(str(exc))
            return False
        if config.server.data_dir.resolve() != self.config.server.data_dir.resolve():
            self.status("server.data_dir changed. Please reopen the TUI to use the new task store.")
            return False
        self.config = config
        self.backend.config = config
        panel = self.main_screen.query_one(SettingsView)
        changed = panel.config != config
        panel.config = config
        if project_added or (changed and panel.doc and not panel.doc.changed_paths):
            panel.reload()
        for table in self.main_screen.query(StatusTable):
            table.glyphs = config.tui.glyphs
        return True

    async def project_added(self, name: str | None) -> None:
        if name is None or not self._reload_config(project_added=True):
            return
        panel = self.main_screen.query_one(SettingsView)
        if self.server_info:
            panel.restart_dir = panel.server_dir
            panel.hints()
        tabs = self.main_screen.query_one("#projects", Tabs)
        index = len(self.projects)
        await tabs.add_tab(Tab(Content(name), id=f"project-{index}"))
        self.projects.append(name)
        self.action_jump(index)
        self.refresh_data()

    def action_settings_save(self) -> None:
        self.main_screen.query_one(SettingsView).review()

    def action_settings_discard(self) -> None:
        self.main_screen.query_one(SettingsView).reload()

    def action_settings_restart(self) -> None:
        self.main_screen.query_one(SettingsView).restart_server()

    def action_settings_commit(self) -> None:
        self.main_screen.query_one(SettingsView).commit_dialog()

    def action_agents(self) -> None:
        self._set_mode("agents")

    def action_autopilot(self) -> None:
        self._set_mode("autopilot")

    @on(DataTable.RowHighlighted, "#autopilot-runs")
    def highlight_run(self) -> None:
        if self.view.mode == "autopilot":
            self._actions()

    def action_run_stop(self) -> None:
        if run := self.run_panel.selected:
            self._execute(partial(self.backend.stop_autopilot, run["project"], run["milestone"]))

    def action_run_launch(self) -> None:
        run = self.run_panel.selected
        if not run or not self._reload_config():
            return
        project, milestone = run["project"], run["milestone"]

        shown = autopilot.current_budgets(self.config)

        def launch() -> str:
            _, state = autopilot.launch_background(self.config, project, milestone, resume=run["status"] != "planned")
            return f"{project}/{milestone} running · pid {state.pid}"

        def confirmed(answer: bool | None) -> None:
            if answer is not None and self._reload_config():
                if autopilot.current_budgets(self.config) != shown:
                    self.status("Autopilot budgets changed. Review the new values before confirming.")
                    return
                self._execute(launch)

        self.push_screen(MilestoneDialog(run, self.store), confirmed)

    @work(group="preview", exclusive=True)
    async def action_run_accept(self) -> None:
        run = self.run_panel.selected
        if not run or not self._reload_config():
            return
        project, milestone = run["project"], run["milestone"]
        try:
            # A running server may still have the configuration it started with.
            local = LocalBackend(self.config, self.store)
            view = await asyncio.to_thread(local.acceptance, project, milestone)
        except Exception as exc:
            self.status(str(exc))
            return

        def merge_milestone(partial_milestone: bool) -> Row:
            branch = integration.milestone_branch(self.config, project, milestone)
            if (view["project"], view["milestone"], view["branch"]) != (project, milestone, branch):
                raise integration.IntegrationError("Milestone registration differs from the displayed preview")
            return integration.accept(self.config, self.store, project, branch, by="tui", partial=partial_milestone)

        def confirmed(partial_milestone: bool | None) -> None:
            if partial_milestone is not None and self._reload_config():
                self._execute(partial(merge_milestone, partial_milestone))

        current = self.run_panel.selected
        if (self.view.mode == "autopilot" and self.screen is self.main_screen and current
                and (current["project"], current["milestone"]) == (project, milestone)):
            self.push_screen(MilestoneDialog(run, self.store, view), confirmed)

    def _set_mode(self, mode: Mode) -> None:
        self.drawer = False
        self.view.mode = mode
        self._layout_panes()
        self._actions()
        if mode == "autopilot":
            self.refresh_data()
        if mode == "gantt":
            self.main_screen.query_one(ProjectChart).load(self.backend, self.project)
        self.main_screen.query_one(self._view_target()).focus()

    def action_agent_overview(self) -> None:
        if agent := self.agent_panel.selected:
            self._open_task(agent["task"])

    def action_agent_log(self) -> None:
        if agent := self.agent_panel.selected:
            self._open_task(agent["task"], "page-log")

    @on(DataTable.RowSelected, "#agents")
    def open_agent_task(self, event: DataTable.RowSelected) -> None:
        if self.view.mode == "agents" and event.row_key.value:
            self._open_task(event.row_key.value)

    @on(DataTable.RowHighlighted, "#agents")
    def highlight_agent(self) -> None:
        if self.view.mode == "agents":
            self._actions()

    @on(OptionList.OptionSelected, "#gantt")
    def open_chart_task(self, event: OptionList.OptionSelected) -> None:
        if not event.option.id:
            return
        chart = self.main_screen.query_one(ProjectChart)
        row = chart.tasks[event.option.id]
        planned = dict(row, round=0) if not any(t["id"] == row["id"] for t in self.tasks) else None
        self._open_task(row["id"], planned=planned)

    def _open_task(self, task_id: str, page: str = "page-overview", *, planned: Row | None = None) -> None:
        self.opened_task = self.view.selected = task_id
        self.planned = planned
        self.main_screen.query_one("#pages", Tabs).active = page
        self._rows(refresh_detail=True)
        self._set_mode("tasks")

    def action_event_filter(self) -> None:
        if self.view.mode == "tasks":
            self.main_screen.query_one(TaskPages).filter_types()

    def action_move_task(self, delta: int) -> None:
        if self.visible_tasks:
            index = (self.table.cursor_row + delta) % len(self.visible_tasks)
            self.table.move_cursor(row=index)
            self._select(self.visible_tasks[index]["id"])

    def action_jump(self, index: int) -> None:
        if index < len(self.projects):
            self.main_screen.query_one("#projects", Tabs).active = f"project-{index}"

    def action_project(self) -> None:
        self.action_jump((self.projects.index(self.project) + 1) % len(self.projects))

    def action_filter(self) -> None:
        if self.size.width < 60:
            return
        self.drawer = True
        self._layout_panes()
        self.main_screen.query_one("#filter", Input).focus()

    @on(Input.Changed, "#filter")
    def update_filter(self, event: Input.Changed) -> None:
        if self.view.text != event.value:
            self.view.text = event.value
            self._rows()

    @on(Input.Submitted, "#filter")
    def action_task_focus(self) -> None:
        self.table.focus()

    def action_done(self) -> None:
        self.view.show_done = not self.view.show_done
        self._rows()

    def action_sort(self) -> None:
        self.view.sort = SORTS[(SORTS.index(self.view.sort) + 1) % len(SORTS)]
        self._rows()

    def action_animation(self) -> None:
        self.view.animation = not self.view.animation
        self._refresh_lights()

    def action_groups(self) -> None:
        def apply(groups: list[str] | None) -> None:
            if groups is not None:
                self.view.groups = groups
                self._rows()
        self.push_screen(GroupsDialog(self.view.groups), apply)

    def action_help(self) -> None:
        self.push_screen(HelpDialog())

    def _allowed(self) -> dict[str, str]:
        if self.view.mode == "autopilot":
            return self.run_panel.actions()
        if self.view.mode == "agents":
            actions = {}
            if self.agent_panel.selected:
                actions = {"agent_overview": "Enter overview", "agent_log": "l log"}
            if self._abort_target():
                actions["abort"] = "x abort"
            return actions
        actions = {"submit": "s submit"} if self.config.projects else {}
        if (task := self.task) and not self.planned:
            if task["state"] not in TERMINAL:
                actions["abort"] = "x abort"
            if task["state"] == State.FAILED:
                actions["reopen"] = "r reopen"
            if task["state"] == State.AWAITING_HUMAN:
                actions["approve"] = "a approve"
            if self.view.mode == "tasks" and task["state"] == State.APPROVED:
                actions["merge"] = "m merge"
        return actions

    def _actions(self) -> None:
        self.main_screen.query_one("#actions", Static).update(key_hints(self._allowed().items()))

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if hasattr(self, "main_screen") and self.screen is not self.main_screen:
            return super().check_action(action, parameters) if action == "quit" else False
        if action == "doctor_abort":
            return (self.view.mode == "settings"
                    and self.main_screen.query_one(SettingsView).abort_event is not None)
        if action == "settings_add_project":
            return self.view.mode == "settings" and not self.project
        if action.startswith("settings_"):
            return self.view.mode == "settings"
        if self.view.mode == "autopilot" and action in {
                "sidebar", "filter", "task_focus", "sort", "groups", "done", "move_task"}:
            return False
        if action in {"run_launch", "run_stop", "run_accept"}:
            return self.view.mode == "autopilot" and not self.writing and action in self._allowed()
        if self.view.mode == "settings" and action == "task_focus":
            return False
        if self.view.mode == "settings" and action in {
                "submit", "reopen", "abort", "approve", "sidebar", "filter", "sort", "groups", "done", "move_task"}:
            return False
        if action in {"submit", "reopen", "abort", "approve", "merge"}:
            return not self.writing and action in self._allowed()
        if action in {"agent_overview", "agent_log"}:
            return self.view.mode == "agents" and self.agent_panel.selected is not None
        if action == "start_server":
            return not self.writing and self.server_info is None
        return True

    def action_submit(self) -> None:
        if not self.project:
            self.push_screen(ProjectDialog(self.backend.projects()), self._submit_dialog)
        else:
            self._submit_dialog(self.project)

    def _submit_dialog(self, project: str | None) -> None:
        if project is None:
            return
        try:
            specs = self.backend.submittable(project)
        except Exception as exc:
            self.status(str(exc))
            return
        if not specs:
            self.status(f"No unsubmitted task specs in {self.config.project(project).tasks_dir}")
            return
        self._task_dialog("submit", project, self.backend.submit, specs)

    def _task_dialog(self, action: str, target: str, operation: Callable[..., Row],
                     specs: list[Path] | None = None) -> None:
        def confirmed(fields: Row | None) -> None:
            if fields is not None:
                self._execute(partial(operation, **fields))
        self.push_screen(TaskDialog(action, target, sorted(self.config.profiles), specs), confirmed)

    def action_reopen(self) -> None:
        if task := self.task:
            self._task_dialog("reopen", task["id"], partial(self.backend.reopen, task["id"]))

    def action_abort(self) -> None:
        if task_id := self._abort_target():
            self._task_dialog("abort", task_id, partial(self.backend.abort, task_id))

    def _abort_target(self) -> str | None:
        if self.view.mode == "agents":
            agent = self.agent_panel.selected
            return agent["task"] if agent and agent["state"] not in TERMINAL else None
        return self.task["id"] if self.task else None

    @work(group="preview", exclusive=True)
    async def action_approve(self) -> None:
        task_id = self.view.selected
        if not task_id:
            return
        try:
            preview = await asyncio.to_thread(self.backend.approval_preview, task_id)
        except Exception as exc:
            self.status(str(exc))
            return

        def confirmed(merge: bool | None) -> None:
            if merge is not None:
                self._execute(partial(self.backend.approve, task_id, merge=merge, permits=preview.permits))

        if task_id == self.view.selected and self.screen is self.main_screen:
            self.push_screen(ApproveDialog(preview), confirmed)

    @work(group="preview", exclusive=True)
    async def action_merge(self) -> None:
        task_id = self.view.selected
        if not task_id:
            return
        try:
            preview = await asyncio.to_thread(ops.merge_preview, self.config, self.store, task_id)
        except Exception as exc:
            self.status(str(exc))
            return

        def confirmed(method: str | None) -> None:
            if method is not None:
                self._execute(partial(ops.merge, self.config, self.store, task_id, method=method, by="tui"))

        if self.view.mode == "tasks" and task_id == self.view.selected and self.screen is self.main_screen:
            self.push_screen(MergeDialog(preview), confirmed)

    def action_start_server(self) -> None:
        from orch.cli import _start_server

        def start() -> str:
            if _start_server(self.config, self.config.server.host, self.config.server.port, 5.0):
                raise RuntimeError(f"Server failed to start · {self.config.server.data_dir / 'logs/server.log'}")
            return "Server running"
        self._execute(start)

    @work(group="operation")
    async def _execute(self, operation: Callable[[], Any]) -> None:
        if self.writing:
            return
        self.writing = True
        try:
            result = await asyncio.to_thread(operation)
            if isinstance(result, ops.Approved):
                merge = f" · merged {result.merge_commit}" if result.merged else ""
                self.status(f"{result.id} approved · {result.commit} · {result.patch}{merge}")
            elif isinstance(result, ops.Merged):
                self.status(f"{result.id} merged · {result.merge_commit} in {result.merge_dir}")
            elif isinstance(result, dict) and "merge_commit" in result:
                message = f"Merged {result['merge_commit']} in {result['merge_dir']}"
                if deleted := result.get("deleted_branches"):
                    message += " · Deleted branches " + ", ".join(deleted)
                for warning in result.get("warnings", []):
                    message += f" · Warning: {warning}"
                self.status(message)
            elif isinstance(result, dict):
                state = "abort requested" if result.get("requested") else result["state"]
                self.status(f"{result['id']} · {state}")
            else:
                self.status(str(result))
        except Exception as exc:
            self.status(str(exc))
        finally:
            self.writing = False
            self.refresh_data()
