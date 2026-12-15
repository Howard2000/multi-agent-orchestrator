"""Task page widgets and artifact reads for the selected task."""

import asyncio
from itertools import groupby
from pathlib import Path
import re

from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.widgets import Button, DataTable, Label, Markdown, OptionList, SelectionList, Static, Tab, Tabs

from orch.config import Config
from orch.tui.data import LocalBackend, Row
from orch.tui.dialogs import Dialog
from orch.tui.pages import (DiffFile, diff_segments, filtered_events, full_event, human_duration, local_time,
                            log_rows, overview_phases, parse_diff, report_names, summary, timeline_rows)
from orch.tui.view import Lights, light_group


class TypesDialog(Dialog):
    def __init__(self, types: list[str], selected: set[str] | None) -> None:
        super().__init__()
        self.types = types
        self.selected = selected

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Label("Event types", classes="heading")
            yield SelectionList(*[(t, t, self.selected is None or t in self.selected) for t in self.types])
            with Horizontal():
                yield Button("Apply", id="confirm", variant="primary")
                yield Button("Cancel", id="cancel")

    @on(Button.Pressed, "#confirm")
    def apply_filter(self) -> None:
        self.dismiss(set(self.query_one(SelectionList).selected))


class EventDialog(Dialog):
    def __init__(self, event: Row) -> None:
        super().__init__()
        self.event = event

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(full_event(self.event), markup=False)
            yield Button("Close", id="cancel")


class FileList(OptionList):
    BINDINGS = [("j", "cursor_down", "Next file"), ("k", "cursor_up", "Previous file")]


class PageTabs(Tabs):
    BINDINGS = [("down,enter", "content", "Page content"),
                ("j", "file(1)", "Next file"), ("k", "file(-1)", "Previous file")]

    def action_content(self) -> None:
        pages = self.parent
        if pages:
            for selector in ("#files", "#events", "#page-scroll"):
                widget = pages.query_one(selector)
                if widget.display:
                    widget.focus()
                    break

    def action_file(self, delta: int) -> None:
        if self.parent:
            files = self.parent.query_one(FileList)
            if files.display:
                files.focus()
                (files.action_cursor_down if delta > 0 else files.action_cursor_up)()


class TaskPages(Vertical):
    DEFAULT_CSS = """
    #files { height: auto; max-height: 35%; }
    #page-scroll { height: 1fr; }
    #overview-strip { height: auto; padding: 0 2; }
    #page-text { height: auto; padding: 0 1; }
    #events { height: 1fr; }
    #page-title { height: auto; text-style: bold; }
    """

    def __init__(self) -> None:
        super().__init__(id="task-pages")
        self.context = ("", "")
        self.names: list[str] = []
        self.chosen = ""
        self.diffs: dict[str, DiffFile] = {}
        self.detail: Row | None = None
        self.types: set[str] | None = None
        self.event_count = 0
        self.final = ""
        self.backend: LocalBackend | None = None
        self.phases: tuple[Content, Content] | None = None

    def compose(self) -> ComposeResult:
        yield PageTabs(*(Tab(name, id="page-" + name.lower())
                     for name in ("Overview", "Timeline", "Diff", "Log", "Report", "Events")), id="pages")
        yield Static(id="page-title", markup=False)
        yield FileList(id="files", markup=False)
        yield DataTable(id="events", cursor_type="row")
        yield Static(id="overview-strip", markup=False)
        with VerticalScroll(id="page-scroll"):
            yield Static(id="overview", markup=False)
            yield Static(id="page-text", markup=False)
            yield Markdown(id="report-markdown", open_links=False)

    def on_mount(self) -> None:
        self.strip = self.query_one("#overview-strip", Static)
        # Explicit widths: auto-width columns keep their header's width, truncating
        # "codex_event" to "code" and summaries to eight characters.
        table = self.query_one("#events", DataTable)
        for name, width in (("Line", 5), ("Time", 8), ("Type", 11), ("Round", 5), ("Summary", 100)):
            table.add_column(name, width=width)

    def set_strip(self, task: Row | None, detail: Row | None, config: Config) -> None:
        self.strip.display = task is not None
        self.phases = overview_phases(config, task, detail) if task else None

    def update_light(self, task: Row, cell: Content, lights: Lights) -> None:
        if not self.phases:
            return
        timed = task["state"] == "auto_review" or light_group(task) == "needs me"
        pulse = int(lights.now * 2) if timed else lights.frame
        value = Content.assemble(cell, self.phases[pulse % 2 if lights.animation else 0])
        previous = self.strip.content
        if not isinstance(previous, Content) or not value.is_same(previous):
            self.strip.update(value, layout=not isinstance(previous, Content) or previous.plain[1:] != value.plain[1:])

    def set_page(self, page: str, task_id: str, detail: Row | None, backend: LocalBackend,
                 overview: Content | str, refresh: bool) -> None:
        context = (task_id, page)
        changed = context != self.context
        if changed:
            if task_id != self.context[0]:
                self.types = None
            self.context = context
            self.names, self.chosen, self.diffs, self.final = [], "", {}, ""
            self.query_one(FileList).clear_options()
            self.query_one("#events", DataTable).clear()
            self.event_count = 0
            self.query_one("#page-title", Static).update("")
            self.query_one("#page-text", Static).update("")
            self.query_one("#page-scroll").scroll_home(animate=False)
        self.detail, self.backend = detail, backend
        self.query_one("#overview").display = page == "overview"
        markdown = self.query_one(Markdown)
        if changed or page != "report":
            markdown.display = False
        self.query_one("#page-text").display = page != "overview" and not markdown.display
        self.query_one("#page-scroll").display = page != "events"
        self.query_one("#events").display = page == "events"
        self.query_one("#files").display = page in {"diff", "report"} and bool(self.names)
        self.query_one("#page-title").display = page in {"diff", "report", "events"}
        if page == "overview":
            self._text(overview, changed, "#overview")
            return
        if not detail:
            self._text("Loading…" if task_id else "No task selected", changed)
            return
        events = detail["events"]
        if page == "timeline":
            width = max(1, self.size.width - 4)
            # Fixed columns so every bar starts at the same position:
            # time (8) · label (padded) · duration (right-aligned, 6) · bar.
            label_width = max(12, min(48, width // 2 - 16))
            rows = timeline_rows(events, max(1, width - label_width - 18))
            lines = []
            for number, group in groupby(rows, key=lambda r: r.round):
                lines.append(Content.styled(f"Round {number}", "bold"))
                for r in group:
                    label = Content.styled(r.label, r.style).truncate(label_width, ellipsis=True)
                    label = label.pad_right(label_width - label.cell_length)
                    bar = "█" * r.blocks + ("»" if r.capped else "")
                    lines.append(Content.assemble(f"{r.time} ", label, f" {human_duration(r.duration):>6} ",
                                                  (bar, r.style)))
            self._text(Content("\n").join(lines) if lines else "No transitions yet", changed)
        elif page == "events":
            self._events(events)
        elif page == "log":
            self._log(changed)
        if (changed or refresh) and page in {"diff", "report", "log"}:
            self._read_artifact(context, backend, detail, changed)

    def _text(self, value: Content | str, changed: bool, target: str = "#page-text") -> None:
        widget = self.query_one(target, Static)
        if widget.content == value:
            return
        scroll = self.query_one("#page-scroll", VerticalScroll)
        follow = not changed and scroll.scroll_y >= scroll.max_scroll_y and bool(widget.content)
        widget.update(value)
        if follow:
            self.call_after_refresh(scroll.scroll_end, animate=False, immediate=True)

    def _log(self, changed: bool) -> None:
        if self.detail:
            self._text("\n".join(log_rows(self.detail["events"], self.final)) or "No worker activity yet", changed)

    @work(group="artifact", exclusive=True)
    async def _read_artifact(self, context: tuple[str, str], backend: LocalBackend,
                             detail: Row, changed: bool) -> None:
        task, page = context
        try:
            if page == "diff":
                await self._diff(task, backend, detail["has_worktree"], changed)
            elif page == "log":
                await self._final_message(task, backend, detail, changed)
            else:
                await self._report(task, backend, detail, changed)
        except Exception as exc:
            if self.context == context:
                self.query_one(Markdown).display = False
                self.query_one("#page-text").display = True
                self._text(f"Cannot read {page} · {exc}", changed)

    async def _diff(self, task: str, backend: LocalBackend, live: bool, changed: bool) -> None:
        raw = await asyncio.to_thread(backend.task_diff, task)
        stat = await asyncio.to_thread(backend.task_diff, task, True) if raw and live else ""
        files = parse_diff(raw or "", stat or "")
        if self.context != (task, "diff"):
            return
        self.diffs = {f.path: f for f in files}
        title = "Live worktree diff" if live else "Approved patch"
        self.query_one("#page-title", Static).update(title if raw is not None else "")
        self._files(list(self.diffs), [f"{f.path}   +{f.additions} -{f.deletions}" for f in files])
        if files:
            self._hunks(changed)
        else:
            self._text("no diff available (worktree removed and no approved patch)"
                       if raw is None else "No changes", changed)

    async def _final_message(self, task: str, backend: LocalBackend, detail: Row, changed: bool) -> None:
        finals = [(int(m[1]), name) for name in detail["rounds"]
                  if (m := re.fullmatch(r"r(\d+)\.final\.md", name))]
        final = ""
        if finals:
            number, name = max(finals)
            value = await asyncio.to_thread(backend.task_file, task, "rounds", name)
            final = f"Round {number} final message\n{value}"
        if self.context == (task, "log") and self.final != final:
            self.final = final
            self._log(changed)

    async def _report(self, task: str, backend: LocalBackend, detail: Row, changed: bool) -> None:
        names = report_names(detail)
        self._files(names, names)
        chosen = self.chosen
        if not chosen:
            value = "No reports available"
        elif chosen == "report.md":
            value = detail["report"]
        elif chosen.startswith(("rounds/", "reviews/")):
            value = await asyncio.to_thread(backend.task_file, task, *chosen.split("/", 1))
        else:
            # The HTTP file route serves rounds and reviews. Handoff notes
            # live in the project's shared planning directory.
            value = await asyncio.to_thread(Path(chosen).read_text, encoding="utf-8-sig", errors="replace")
        if self.context != (task, "report") or self.chosen != chosen:
            return
        markdown = self.query_one(Markdown)
        markdown.display = bool(chosen) and len(value) <= 64 * 1024
        self.query_one("#page-text").display = not markdown.display
        if not markdown.display:
            self._text(value, changed)
        elif markdown.source != value:
            scroll = self.query_one("#page-scroll", VerticalScroll)
            follow = not changed and scroll.scroll_y >= scroll.max_scroll_y
            await markdown.update(value)
            if follow:
                self.call_after_refresh(scroll.scroll_end, animate=False)

    def _files(self, names: list[str], labels: list[str]) -> None:
        selector = self.query_one(FileList)
        selector.display = bool(names)
        if self.names != names:
            self.chosen = self.chosen if self.chosen in names else next(iter(names), "")
            index = selector.highlighted or 0
            selector.clear_options().add_options([Content(s) for s in labels])
            if names:
                selector.highlighted = min(index, len(names) - 1)
            self.names = names
        else:
            for index, label in enumerate(labels):
                if str(selector.get_option_at_index(index).prompt) != label:
                    selector.replace_option_prompt_at_index(index, Content(label))

    def _hunks(self, changed: bool) -> None:
        self._text(Content.assemble(*diff_segments(self.diffs[self.chosen])), changed)

    @on(OptionList.OptionSelected, "#files")
    def choose_file(self, event: OptionList.OptionSelected) -> None:
        self.chosen = self.names[event.option_index]
        self.query_one("#page-scroll").scroll_home(animate=False)
        if self.context[1] == "diff":
            self._hunks(True)
        elif self.backend and self.detail:
            self._read_artifact(self.context, self.backend, self.detail, True)

    def _events(self, events: list[Row]) -> None:
        table = self.query_one("#events", DataTable)
        follow = table.row_count > 0 and table.scroll_y >= table.max_scroll_y
        for offset, event in filtered_events(events[self.event_count:], self.types):
            number = self.event_count + offset
            table.add_row(str(number), local_time(event), Content(str(event.get("type", ""))),
                          str(event.get("round", "–")), Content(" ".join(summary(event).split())[:100]), key=str(number))
        if follow and self.event_count < len(events):
            table.scroll_end(animate=False)
        self.event_count = len(events)
        self.query_one("#page-title", Static).update("t filter · Enter JSON   " +
            ("all types" if self.types is None else ", ".join(sorted(self.types)) or "no types"))

    def filter_types(self) -> None:
        if self.context[1] != "events" or not self.detail:
            return
        types = sorted({e["type"] for e in self.detail["events"] if e.get("type")})

        def apply(selected: set[str] | None) -> None:
            if selected is not None and self.detail:
                self.types = selected
                self.event_count = 0
                self.query_one("#events", DataTable).clear()
                self._events(self.detail["events"])
        self.app.push_screen(TypesDialog(types, self.types), apply)

    @on(DataTable.RowSelected, "#events")
    def open_event(self, event: DataTable.RowSelected) -> None:
        if self.detail and event.row_key.value:
            self.app.push_screen(EventDialog(self.detail["events"][int(event.row_key.value) - 1]))

