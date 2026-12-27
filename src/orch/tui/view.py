"""Status lights, list ordering, overview formatting and viewer preferences."""

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from itertools import groupby
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
from typing import Any, Literal

from textual.content import Content
from textual.coordinate import Coordinate
from textual.style import Style
from textual.widgets import DataTable

from orch.attention import light_group, needs_me
from orch.config import Config
from orch.locks import read_text_with_retry
from orch.runner import check_status
from orch.states import State
from orch.tui.data import Row


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPINNERS = {
    "preparing": ("⡀", "⢀"),
    "coding": ("⣄", "⣠"),
    "building": ("⣦", "⣴"),
    "testing": ("⣷", "⣾"),
    "checking": ("⣷", "⣾"),
    "fixing": ("⣄", "⣠"),
}
ASCII_SPINNER = "|/-\\"
SPARKLINE_RAMP = "▁▂▃▄▅▆▇█"
ASCII_SPARKLINE_RAMP = "._-~=+*#"
ASCII_LIGHTS = {"needs me": "!", "waiting": ".", "quota": "~", "recovering": "?", "failed": "x",
                "merged": "v", "approved": "+", "draft": "o", "abandoned": "-"}
BLUES = ("#285ab8", "#397adc", "#509cff", "#80bfff", "#509cff", "#397adc")
SORTS = ("attention", "id", "updated", "created")
GROUPS = ("needs me", "running", "waiting", "failed", "draft", "approved", "done")
Mode = Literal["tasks", "gantt", "agents", "autopilot", "settings"]
LIGHTS = {
    "needs me": ("◆", "bold yellow"), "failed": ("✕", "red"), "running": ("⣿", "green"),
    "waiting": ("◐", "blue"), "draft": ("○", "grey50"), "merged": ("✓", "dim green"),
    "approved": ("◇", "cyan"), "abandoned": ("–", "dim grey50"),
    "quota": ("⧗", "blue"), "recovering": ("◜", "orange"),
}


def key_hints(hints: Iterable[tuple[str, str]], separator: str = "   ") -> Content:
    """Join literal labels with click actions on the labels that have one."""
    return Content(separator).join(
        Content.styled(label, Style.from_meta({"@click": f"app.{action}"})) if action else Content(label)
        for action, label in hints
    )


def sparkline(values: list[float | None], width: int, glyphs: str = "unicode") -> str:
    if width <= 0:
        return ""
    shown = values[-width:]
    ramp = ASCII_SPARKLINE_RAMP if glyphs == "ascii" else SPARKLINE_RAMP
    maximum = max((value for value in shown if value is not None and value > 0), default=1)
    bars = [" " if value is None else ramp[int(max(0, value) / maximum * (len(ramp) - 1))] for value in shown]
    return "".join(bars).rjust(width)


def heartbeat(info: Row | None, *, now: datetime, since_tick_s: float | None, animation: bool,
              glyphs: str) -> tuple[str, str, str]:
    ascii_glyphs = glyphs == "ascii"
    if info is None:
        return ("o" if ascii_glyphs else "○"), "dim", "not running"
    interval = info.get("schedule_interval", 0)
    if interval == 0:
        return ("." if ascii_glyphs else "●"), "dim", "scheduler off"
    timestamp = info.get("last_tick") or info.get("started")
    age = max(0, (now - datetime.fromisoformat(timestamp)).total_seconds()) if timestamp else 0
    if age > max(3 * interval, interval + 10):
        return ("X" if ascii_glyphs else "●"), "bold red", f"stalled {int(age)}s"
    pulse = animation and since_tick_s is not None and since_tick_s < 0.6
    symbol = ("*" if pulse else ".") if ascii_glyphs else "●"
    error = info.get("last_tick_error") is not None
    style = f"{'bold' if pulse else 'dim'} {'orange' if error else 'green'}"
    label = f"tick {int(age)}s ago" + (" · tick error" if error else "")
    return symbol, style, label


def spinner_frame(frame: int, animation: bool = True, state: str = "", glyphs: str = "unicode") -> str:
    frames = ASCII_SPINNER if glyphs == "ascii" else SPINNERS.get(state, LIGHTS["running"][0])
    return frames[frame % len(frames) if animation else 0]


def light(task: Row, frame: int = 0, animation: bool = True, glyphs: str = "unicode",
          *, now: float | None = None) -> tuple[str, str]:
    state = task["state"]
    group = "draft" if state == "planned" else light_group(task)
    if group == "failed" and state != State.FAILED:
        group = "recovering"
    elif task.get("quota_until") and group in {"waiting", "running", "needs me"}:
        group = "quota"
    if group == "running":
        return spinner_frame(frame, animation, state, glyphs), "orange" if state == State.FIXING else "green"
    symbol, style = LIGHTS[group]
    if animation:
        if group == "recovering":
            symbol = "◜◝◞◟"[frame % 4]
        elif group in {"needs me", "waiting"}:
            clock = time.monotonic() if now is None else now
            if group == "waiting":
                style = BLUES[int(clock * 3) % len(BLUES)]
            elif int(clock * 2) % 2:
                style = "dim yellow"
    return (ASCII_LIGHTS[group] if glyphs == "ascii" else symbol), style


@dataclass(frozen=True)
class Lights:
    frame: int
    animation: bool
    glyphs: str
    now: float = field(default_factory=lambda: time.monotonic())

    def cell(self, task: Row) -> Content:
        return Content.styled(*light(task, self.frame, self.animation, self.glyphs, now=self.now))


class StatusTable(DataTable):
    DEFAULT_CSS = """
    StatusTable > .datatable--cursor, StatusTable:focus > .datatable--cursor {
        background: transparent; color: $foreground; text-style: bold;
    }
    StatusTable > .datatable--hover { background: transparent; }
    """

    def __init__(self, id: str, *, show_header: bool = True, cell_padding: int = 1) -> None:
        super().__init__(id=id, cursor_type="row", show_header=show_header, show_row_labels=False,
                         cell_padding=cell_padding, cursor_foreground_priority="renderable")
        self.glyphs = "unicode"

    def add_status_columns(self) -> None:
        self.add_column("", key="bar", width=1)
        self.add_column("", key="light", width=1)

    def bar(self, index: int) -> Content:
        if index != self.cursor_row:
            return Content(" ")
        return Content.styled(">" if self.glyphs == "ascii" else "▌", "$accent" if self.has_focus else "dim $accent")

    def _refresh_bar(self, index: int) -> None:
        if 0 <= index < self.row_count:
            self.update_cell_at(Coordinate(index, 0), self.bar(index))

    def watch_cursor_coordinate(self, old: Coordinate, new: Coordinate) -> None:
        super().watch_cursor_coordinate(old, new)
        if old.row != new.row:
            self._refresh_bar(old.row)
            self._refresh_bar(new.row)

    def watch_has_focus(self, has_focus: bool) -> None:
        super().watch_has_focus(has_focus)
        if self.is_mounted:
            self._refresh_bar(self.cursor_row)

    def update_light(self, key: str, cell: Content) -> None:
        if not cell.is_same(self.get_cell(key, "light")):
            self.update_cell(key, "light", cell)


@dataclass
class View:
    selected: str | None = None
    text: str = ""
    groups: list[str] = field(default_factory=list)
    show_done: bool = False
    sort: str = "attention"
    animation: bool = True
    mode: Mode = "tasks"
    sidebar_tasks: bool = True
    sidebar_gantt: bool = False
    sidebar_agents: bool = False
    sidebar_settings: bool = False
    sidebar_autopilot: bool = False

    @property
    def sidebar(self) -> bool:
        return getattr(self, f"sidebar_{self.mode}")

    @sidebar.setter
    def sidebar(self, visible: bool) -> None:
        setattr(self, f"sidebar_{self.mode}", visible)


def filter_tasks(tasks: list[Row], view: View) -> list[Row]:
    rows = []
    needle = view.text.casefold()
    for task in tasks:
        state = task["state"]
        done = state in {State.MERGED, State.ABANDONED}
        if done and not view.show_done:
            continue
        if needle not in task["id"].casefold() and needle not in (task.get("title") or "").casefold():
            continue
        groups = {light_group(task)}
        if needs_me(task):
            groups.add("needs me")
        if done:
            groups.add("done")
        if view.groups and groups.isdisjoint(view.groups):
            continue
        rows.append(task)
    return rows


def sort_tasks(tasks: list[Row], order: str) -> list[Row]:
    rows = sorted(tasks, key=lambda task: task["id"])
    if order != "id":
        key = "created" if order == "created" else "updated"
        rows.sort(key=lambda task: datetime.fromisoformat(task[key]).timestamp(), reverse=True)
    if order == "attention":
        ranks = list(LIGHTS)
        rows.sort(key=lambda task: ranks.index(light_group(task)))
    return rows


def load_preferences(path: Path) -> tuple[str, dict[str, View], bool]:
    try:
        data = json.loads(read_text_with_retry(path))
        views = {}
        for name, values in data["views"].items():
            gantt = values.pop("gantt", False)
            if type(gantt) is not bool:
                raise ValueError("invalid gantt preference")
            values.setdefault("mode", "gantt" if gantt else "tasks")
            views[name] = View(**values)
        for view in views.values():
            if (not isinstance(view.text, str) or not isinstance(view.groups, list)
                    or not set(view.groups).issubset(GROUPS) or view.sort not in SORTS
                    or view.mode not in ("tasks", "gantt", "agents", "autopilot", "settings")
                    or any(type(v) is not bool for v in (view.show_done, view.animation, view.sidebar_tasks,
                                                         view.sidebar_gantt, view.sidebar_agents,
                                                         view.sidebar_settings, view.sidebar_autopilot))
                    or not isinstance(view.selected, (str, type(None)))):
                raise ValueError("invalid view")
        return data["project"], views, data.get("commit_after_save") is True
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "", {}, False


def load_views(path: Path) -> tuple[str, dict[str, View]]:
    project, views, _ = load_preferences(path)
    return project, views


def save_views(path: Path, project: str, views: dict[str, View], *, commit_after_save: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
    try:
        temp.write_text(json.dumps({"project": project, "commit_after_save": commit_after_save,
                                    "views": {key: asdict(v) for key, v in views.items()}},
                                   ensure_ascii=False), encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def overview(config: Config, task: Row, detail: Row, tasks: list[Row]) -> str:
    meta = detail["meta"]
    events = detail["events"]
    profile = config.profiles.get(meta.get("profile"))
    project = config.projects.get(meta["project"])
    base = meta.get("base_branch") or (f"{project.base_branch} (project default)" if project else "—")
    total = meta.get("tokens_billable", 0)
    budget = meta.get("token_budget_per_task", config.limits.token_budget_per_task)
    if budget is None:
        budget = "no limit"
    reviews = [e for e in events if e["type"] == "review"]
    verdict = reviews[-1].get("verdict", "—") if reviews else "—"
    states = {row["id"]: row["state"] for row in tasks}
    deps = ", ".join(f"{dep} ({states.get(dep, 'unsubmitted')})" for dep in detail["depends_on"])
    lines = [
        f"{task['id']} · {meta['title']}", "",
        f"Project   {meta['project']}",
        f"Branch    {meta.get('branch') or '—'} → {base}",
        f"Profile   {meta.get('profile') or '—'}" + (f" ({profile.model_label} / {profile.effort_label})" if profile else ""),
        f"Reviews   {len(reviews)} · last verdict {verdict}",
        f"Tokens    {total} total · {total - meta.get('budget_base', 0)} / {budget} this cycle",
        f"Depends on   {deps or '—'}", "",
    ]
    if task["state"] == State.APPROVED:
        lines.extend(("Approved, not merged — press m to merge", ""))
    for kind, label in (("check", "Checks"), ("audit", "Audit")):
        outcomes = []
        for event in events:
            if event["type"] != kind or event.get("round") != meta["round"]:
                continue
            if kind == "check":
                status = check_status(event)
                if event.get("source") == "integration":
                    status += " (integration)"
            else:
                status = event.get("warning") or ", ".join(event.get("violations", []))
                status = status or ("passed" if event.get("ok", True) else "failed")
            outcomes.append(" ".join(filter(None, (event.get("name") or event.get("check"), status))))
        lines.append(f"{label}   {', '.join(outcomes) or '—'}")
    error: dict[str, Any] = next((e for e in reversed(events) if e["type"] == "error"), {})
    reason = next((e["reason"] for e in reversed(events) if e["type"] == "state" and e.get("reason")), None)
    if error or reason:
        lines.append("Last error / hint   " + " · ".join(filter(None, (
            error.get("message") or error.get("reason") or reason, error.get("hint")))))
    changed = next((e["changed"] for e in reversed(events) if e["type"] == "audit" and "changed" in e), None)
    if changed is not None:
        lines.append(f"Changed files ({len(changed)})   " + ", ".join(changed))
    lines.append(f"Worktree   {meta.get('worktree') or '—'}")
    lines.extend(("", "Sessions"))
    sessions = detail.get("sessions", [])
    for session in sessions:
        spans = []
        for _, group in groupby(enumerate(session["rounds"]), key=lambda pair: pair[1] - pair[0]):
            rounds = [number for _, number in group]
            spans.append(f"r{rounds[0]}–r{rounds[-1]}" if len(rounds) > 1 else f"r{rounds[0]}")
        profiles = ", ".join(session["profiles"]) or "—"
        marker = (" · restarted" if session["restarted"] else "") + (" · running" if session.get("running") else "")
        lines.append(f"  {session['session'][:8]} · {', '.join(spans) or '—'} · {profiles}{marker}")
        if path := session.get("path"):
            lines.append(f"    {path}")
    if not sessions:
        lines.append("  No sessions recorded")
    if len(sessions) > 1:
        lines.append("  Context was not carried over between these sessions")
    return "\n".join(lines)
