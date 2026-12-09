"""Project a date window into styled terminal rows, independent of Textual."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import groupby
from unicodedata import combining, east_asian_width

from orch.states import TERMINAL
from orch.tui.data import Row
from orch.tui.view import light


ZOOMS = {"day": 3, "week": 1, "month": 0.25}
Segment = tuple[str, str]


@dataclass
class GanttLine:
    segments: list[Segment]
    task_id: str | None = None


def _fit(segments: list[Segment], width: int) -> list[Segment]:
    result = []
    for text, style in segments:
        length = 0
        for i, char in enumerate(text):
            cells = 0 if combining(char) else 2 if east_asian_width(char) in {"W", "F"} else 1
            if length + cells > width:
                text = text[:i]
                break
            length += cells
        result.append((text, style))
        width -= length
    return [*result, (" " * width, "")]


def label_width(width: int) -> int:
    """Columns reserved for the label column; the rest is the date grid."""
    return min(42, width * 2 // 5)


def fit_window(projects: list[Row], *, width: int, today: date) -> tuple[str, date]:
    """The finest zoom (and start date) that shows every planned/actual date and today.

    Falls back to the coarsest zoom anchored so the most recent dates stay visible.
    """
    days = [today]
    for data in projects:
        for row in data.get("rows", []):
            for key in ("planned_start", "planned_end", "actual_start", "actual_end"):
                if row.get(key):
                    days.append(date.fromisoformat(str(row[key])[:10]))
        for milestone in data.get("milestones", []):
            if milestone.get("due"):
                days.append(date.fromisoformat(str(milestone["due"])[:10]))
    grid = max(1, width - label_width(width))
    first, last = min(days) - timedelta(days=1), max(days) + timedelta(days=1)
    span = (last - first).days + 1
    for zoom, scale in ZOOMS.items():
        if span * scale <= grid:
            return zoom, first
    zoom = list(ZOOMS)[-1]
    return zoom, last - timedelta(days=int(grid / ZOOMS[zoom]) - 1)


def render_gantt(data: Row, *, width: int, start: date, zoom: str, today: date) -> list[GanttLine]:
    scale = ZOOMS[zoom]
    labels = min(42, max(0, width * 2 // 5))
    columns = max(0, width - labels)
    marker = int(((today - start).days * scale) // 1)

    def column(value: str) -> int:
        return int(((date.fromisoformat(value) - start).days * scale) // 1)

    def line(label: list[Segment], bars: list[tuple[str, str, str, str]],
             task_id: str | None = None, running: bool = False, ruler: bool = False) -> GanttLine:
        grid = [(" ", "")] * columns
        if ruler:
            step = {"day": 9, "week": 7, "month": 8}[zoom]
            for pos in range(0, columns, step):
                stamp = start + timedelta(days=int(pos / scale))
                for i, char in enumerate(stamp.strftime("%m-%d")[:columns - pos]):
                    grid[pos + i] = (char, "bold")
        for first, last, glyph, style in bars:
            left, right = column(first), column(last) + max(1, int(scale))
            if running and glyph == "█":
                right = marker + 1
            for i in range(max(0, left), min(columns, right)):
                grid[i] = (glyph, style)
        if 0 <= marker < columns:
            char, style = grid[marker]
            if running:
                grid[marker] = ("▌", style + " on dark_cyan")
            elif char == " ":
                grid[marker] = ("│", "bold cyan")
            else:
                grid[marker] = (char, style + " on dark_cyan")
        result = _fit(label, labels)
        for style, pieces in groupby(grid, key=lambda cell: cell[1]):
            result.append(("".join(char for char, _ in pieces), style))
        return GanttLine(result, task_id)

    lines = [line([(f"{data.get('project', '')} · {zoom}", "bold")], [], ruler=True)]
    groups: dict[str | None, list[Row]] = defaultdict(list)
    unscheduled = []
    for row in data["rows"]:
        if any(row.get(key) for key in ("planned_start", "planned_end", "actual_start", "actual_end")):
            groups[row.get("milestone")].append(row)
        else:
            unscheduled.append(row)

    def task_line(row: Row) -> GanttLine:
        symbol, style = light(row, animation=False)
        label = [(f"  {symbol} ", style), (row["id"], "")]
        label.extend((f" ⇠{dep}", "yellow") for dep in row.get("blocked_by", []))
        if row.get("late"):
            label.append((" late", "red"))
        bars = []
        running = bool(row.get("actual_start") and row["state"] not in TERMINAL)
        for kind, glyph, color in (("planned", "░", "dim"), ("actual", "█", style)):
            first = row.get(kind + "_start") or row.get(kind + "_end")
            if first:
                last = today.isoformat() if kind == "actual" and running else row.get(kind + "_end") or first
                bars.append((first, last, glyph, color))
        return line(label, bars, row["id"], running)

    for milestone in data.get("milestones", []):
        rows = groups.pop(milestone["id"], [])
        starts = [r["planned_start"] for r in rows if r.get("planned_start")]
        ends = [r["planned_end"] for r in rows if r.get("planned_end")]
        if due := milestone.get("due"):
            ends.append(due)
        span = [(min(starts or ends), max(ends or starts), "░", "bold dim")] if starts or ends else []
        lines.append(line([(milestone["title"], "bold")], span))
        lines.extend(map(task_line, rows))
    for rows in groups.values():
        lines.extend(map(task_line, rows))
    if unscheduled:
        lines.append(line([("unscheduled", "bold")], []))
        lines.extend(map(task_line, unscheduled))
    return lines
