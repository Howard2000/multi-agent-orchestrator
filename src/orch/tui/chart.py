"""Interactive project gantt date window and row selection."""

import asyncio
from datetime import date, timedelta

from textual import events, work
from textual.content import Content
from textual.widgets import OptionList
from textual.widgets.option_list import Option

from orch.tui.data import LocalBackend, Row
from orch.tui.gantt import ZOOMS, fit_window, label_width, render_gantt


class ProjectChart(OptionList):
    BINDINGS = [
        ("plus,equals_sign", "zoom(1)", "Zoom in"), ("minus", "zoom(-1)", "Zoom out"),
        ("left", "pan(-1)", "Earlier"), ("right", "pan(1)", "Later"),
        ("home", "fit", "Fit"),
    ]

    def __init__(self) -> None:
        super().__init__(id="gantt", compact=True, markup=False)
        self.zoom = "week"
        self.start = date.today() - timedelta(days=7)
        # Fit the window to the data until the user zooms or pans; Home fits again.
        self.auto_fit = True
        self.projects: list[Row] = []
        self.tasks: dict[str, Row] = {}
        self.project: str | None = None

    @work(group="chart", exclusive=True)
    async def load(self, backend: LocalBackend, project: str) -> None:
        if project != self.project:
            self.projects = []
            self.tasks.clear()
            self.clear_options()
            self.auto_fit = True
        self.project = project
        names = [project] if project else backend.projects()
        try:
            projects = await asyncio.to_thread(lambda: [backend.project_gantt(name) for name in names])
        except Exception as exc:
            self.projects = []
            self.clear_options().add_option(Option(Content(f"Cannot read gantt · {exc}"), disabled=True))
            return
        if projects != self.projects or not self.option_count:
            self.projects = projects
            self.redraw()

    def redraw(self) -> None:
        selected = self.highlighted_option.id if self.highlighted_option else None
        options = []
        self.tasks = {}
        if self.auto_fit and self.projects:
            self.zoom, self.start = fit_window(
                self.projects, width=max(1, self.scrollable_content_region.width - 2), today=date.today())
        for data in self.projects:
            project = data["project"]
            for task in data["rows"]:
                self.tasks[f"{project}/{task['id']}"] = dict(task, project=project)
            for line in render_gantt(data, width=max(1, self.scrollable_content_region.width - 2),
                                     start=self.start, zoom=self.zoom, today=date.today()):
                key = f"{project}/{line.task_id}" if line.task_id else None
                options.append(Option(Content.assemble(*line.segments), id=key,
                                      disabled=line.task_id is None))
        self.clear_options().add_options(options)
        selected = selected if selected in self.tasks else next((o.id for o in options if o.id), None)
        if selected:
            self.highlighted = self.get_option_index(selected)

    def on_resize(self, event: events.Resize) -> None:
        if self.projects:
            self.redraw()

    def action_zoom(self, direction: int) -> None:
        levels = list(ZOOMS)
        self.auto_fit = False
        self.zoom = levels[(levels.index(self.zoom) - direction) % len(levels)]
        self.redraw()

    def action_pan(self, direction: int) -> None:
        grid = self.scrollable_content_region.width
        grid -= label_width(grid)
        self.auto_fit = False
        self.start += timedelta(days=direction * max(1, int(grid / ZOOMS[self.zoom] / 4)))
        self.redraw()

    def action_fit(self) -> None:
        self.auto_fit = True
        self.redraw()

