"""Live driver table, process details, and scheduler slot display."""

from datetime import datetime

from textual import on
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.content import Content
from textual.widgets import DataTable, Static

from orch.tui.data import Row
from orch.tui.pages import human_duration, local_time
from orch.tui.view import Lights, StatusTable, sparkline


COLUMNS = ("Task", "Project", "Phase", "Round", "Model / Effort", "Session", "Elapsed", "Tokens",
           "Tok/turn", "Time/turn", "RSS")


def _turn_cell(turns: list[Row], key: str, glyphs: str) -> Content:
    if not turns:
        return Content("—")
    shown = turns[-8:]
    bars = sparkline([turn[key] for turn in shown], 8, glyphs)
    padding = 8 - len(shown)
    return Content.assemble(bars[:padding], *(
        (bar, "red" if bar != " " and turn["ok"] is False else "")
        for bar, turn in zip(bars[padding:], shown)
    ))


def _compact_tokens(tokens: int) -> str:
    if abs(tokens) >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    if abs(tokens) >= 1_000:
        return f"{tokens / 1_000:.1f}k"
    return str(tokens)


def _turn_lines(turns: list[Row], glyphs: str) -> list[str]:
    tokens = [turn["tokens"] for turn in turns]
    durations = [turn["duration_s"] for turn in turns]
    token_summary = [f"last {_compact_tokens(tokens[-1])}"]
    time_summary = [f"last {human_duration(durations[-1], separator=' ') or '—'}"]
    if len(turns) > 1:
        token_summary.append(f"max {_compact_tokens(max(tokens))}")
        longest = max((duration for duration in durations if duration is not None), default=None)
        time_summary.append(f"max {human_duration(longest, separator=' ') or '—'}")
    token_summary.extend((f"total {_compact_tokens(sum(tokens))}", f"{len(turns)} {'turn' if len(turns) == 1 else 'turns'}"))
    return [f"Tokens/turn  {sparkline(tokens, 20, glyphs)}  {' · '.join(token_summary)}",
            f"Time/turn    {sparkline(durations, 20, glyphs)}  {' · '.join(time_summary)}"]


def _full(slots: Row) -> bool:
    return slots["limit"] is not None and slots["used"] >= slots["limit"]


def _quota_reason(until: str) -> str:
    local = datetime.fromisoformat(until).astimezone()
    return f"worker quota until {local:%H:%M}"


def _waiting_reason(task: Row, slots: Row) -> str:
    if until := task.get("quota_until"):
        return _quota_reason(until)
    dependencies = task.get("blocked_by", [])
    if dependencies is None:
        return "dependencies unavailable"
    if dependencies:
        return "dependencies " + ", ".join(dependencies)
    if _full(slots["global"]):
        return "global limit"
    project = slots["projects"].get(task["project"])
    if project and _full(project):
        return "project limit"
    return "waiting for scheduler"


def _project_slots(projects: Row, project: str) -> list[str]:
    parts = []
    for name, counts in projects.items():
        if name == project or (not project and (counts["limit"] is not None or counts["used"] or counts["waiting"])):
            cap = f"/{counts['limit']}" if counts["limit"] is not None else ""
            parts.append(f"{name} {counts['used']}{cap}" + (" (full)" if _full(counts) else ""))
    return parts


def _rss(process: Row) -> str:
    rss = process.get("rss_mb")
    return f"{rss:.1f} MB" if rss is not None else "—"


def _process_lines(agent: Row, worker: Row) -> list[str]:
    root = worker["pid"]
    name = next((child["name"] for child in agent["children"] if child["pid"] == root), worker["role"])
    tree = worker["tree"]
    pids = {child["pid"] for child in tree}
    branches: dict[int, list[Row]] = {}
    for child in tree:
        parent = child.get("ppid")
        branches.setdefault(parent if parent in pids else root, []).append(child)
    lines = [f"{name} {root} · {_rss(worker)}"]

    def walk(pid: int, indent: str) -> None:
        children = branches.pop(pid, [])
        for index, child in enumerate(children):
            last = index == len(children) - 1
            connector = "└─ " if last else "├─ "
            lines.append(f"{indent}{connector}{child['name']} {child['pid']} · {_rss(child)}")
            walk(child["pid"], indent + ("   " if last else "│  "))

    walk(root, "")
    return lines


class AgentsView(Vertical):
    DEFAULT_CSS = """
    #agent-slots, #agent-detail { height: auto; padding: 0 1; }
    #agents { height: 2fr; min-height: 3; }
    #agent-info { height: 1fr; min-height: 3; }
    """

    def __init__(self) -> None:
        super().__init__(id="agents-view")
        self.rows: list[Row] = []
        self.widths: list[int] = []
        self.waiting_lines: list[str] = []

    def compose(self) -> ComposeResult:
        yield Static(id="agent-slots", markup=False)
        yield StatusTable("agents", cell_padding=0)
        with VerticalScroll(id="agent-info"):
            yield Static(id="agent-detail", markup=False)

    def on_mount(self) -> None:
        self.table = self.query_one("#agents", StatusTable)

    @property
    def selected(self) -> Row | None:
        index = self.table.cursor_row
        return self.rows[index] if 0 <= index < len(self.rows) else None

    def update_rows(self, rows: list[Row], slots: Row, project: str, waiting: list[Row],
                    lights: Lights, width: int) -> None:
        selected = self.selected
        old_ids = [row["task"] for row in self.rows]
        ids = [row["task"] for row in rows]
        self.rows = rows
        table = self.table
        top = self.query_one("#agent-slots", Static)
        top.display = table.display = bool(rows)
        counts = slots["projects"]
        waiting_count = counts[project]["waiting"] if project in counts else len(waiting)
        global_slots = slots["global"]
        usage = f"slots {global_slots['used']}/{global_slots['limit']}"
        project_usage = _project_slots(counts, project)
        self.waiting_lines = [f"{task['id']} · {_waiting_reason(task, slots)}" for task in waiting]
        if not rows:
            table.clear()
            lines = [f"No agents running · {usage} · waiting {waiting_count}"]
            if project_usage:
                lines.append(" · ".join(project_usage))
            lines.extend(self.waiting_lines)
            self.query_one("#agent-detail", Static).update("\n".join(lines))
            return
        top.update(" · ".join((usage, *project_usage, f"waiting {waiting_count}")))
        self._table_rows(ids, old_ids, selected, lights, width)
        self._details()

    def _table_rows(self, ids: list[str], old_ids: list[str], selected: Row | None,
                    lights: Lights, width: int) -> None:
        table = self.table
        cells = []
        for agent in self.rows:
            worker = agent.get("worker")
            cycle, budget = agent["tokens_cycle"], agent["budget"]
            model = f"{agent['model']} / {agent['effort']}" if agent.get("model") else "—"
            until = agent.get("quota_until")
            phase = _quota_reason(until) if until else agent["state"]
            turns = agent.get("turns", [])
            cells.append([
                Content(agent["task"]), Content(agent["project"]),
                Content(phase), Content(f"r{agent['round']}"), Content(model),
                Content((agent.get("session") or "—")[:8]), Content(human_duration((worker or agent)["elapsed_s"])),
                Content(str(cycle)) if budget is None else
                Content.styled(f"{cycle}/{budget}", "red" if cycle > budget else ""),
                _turn_cell(turns, "tokens", table.glyphs), _turn_cell(turns, "duration_s", table.glyphs),
                Content(_rss(worker or {})),
            ])
        widths = [max(len(name), *(row[index].cell_length for row in cells)) + 1
                  for index, name in enumerate(COLUMNS)]
        activity_width = max(8, width - 2 - sum(widths))
        widths.append(activity_width)
        rebuild = ids != old_ids or widths != self.widths
        if rebuild:
            table.clear(columns=True)
            table.add_status_columns()
            for index, (name, width) in enumerate(zip((*COLUMNS, "Activity"), widths)):
                table.add_column(name, key=str(index), width=width)
            self.widths = widths
        for agent, row in zip(self.rows, cells):
            activity = agent.get("last_activity") or {}
            row.append(Content(activity.get("summary", "—")).truncate(activity_width, ellipsis=True))
            if rebuild:
                table.add_row(table.bar(table.row_count), lights.cell(agent), *row, key=agent["task"])
            else:
                table.update_light(agent["task"], lights.cell(agent))
                for index, cell in enumerate(row):
                    if not cell.is_same(table.get_cell(agent["task"], str(index))):
                        table.update_cell(agent["task"], str(index), cell)
        if rebuild and selected and selected["task"] in ids:
            table.move_cursor(row=ids.index(selected["task"]))

    @on(DataTable.RowHighlighted, "#agents")
    def _details(self) -> None:
        if agent := self.selected:
            worker, activity = agent.get("worker"), agent.get("last_activity")
            lines = [f"Session  {agent.get('session') or '—'}"]
            if activity:
                description = " · ".join(filter(None, (local_time(activity), activity["kind"] or activity["type"],
                                                        activity["summary"])))
                lines.append(f"Activity  {description}")
            if turns := agent.get("turns"):
                lines.extend(_turn_lines(turns, self.table.glyphs))
            if worker:
                lines.extend((f"Process tree · {worker['role']}", *_process_lines(agent, worker)))
            else:
                lines.append("No active child process")
            if self.waiting_lines:
                lines.extend(("", "Waiting tasks", *self.waiting_lines))
            self.query_one("#agent-detail", Static).update("\n".join(lines))

    def update_lights(self, lights: Lights) -> None:
        for agent in self.rows:
            self.table.update_light(agent["task"], lights.cell(agent))
