"""Date-grid projections can be exercised without a Textual installation."""

from datetime import date, timedelta

import pytest

from orch.tui.data import Row
from orch.tui.gantt import GanttLine, fit_window, label_width, render_gantt


ORIGIN = date(2026, 11, 10)


def task(name: str, **fields: object) -> Row:
    return {"id": name, "state": "draft", "milestone": "m", **fields}


def chart(rows: list[Row], *, zoom: str = "week", width: int = 80,
          start: date = ORIGIN) -> list[GanttLine]:
    data = {"project": "demo", "milestones": [{"id": "m", "title": "Release", "due": "2026-11-20"}],
            "rows": rows}
    return render_gantt(data, width=width, start=start, zoom=zoom, today=ORIGIN + timedelta(days=4))


def plain(line: GanttLine) -> str:
    return "".join(text for text, _ in line.segments)


def test_gantt_layers_milestones_and_labels() -> None:
    planned = task("P", planned_start="2026-11-10", planned_end="2026-11-12")
    actual = task("A", state="merged", actual_start="2026-11-11", actual_end="2026-11-12")
    both = task("B", state="coding", planned_start="2026-11-10", planned_end="2026-11-16",
                actual_start="2026-11-12", actual_end="2026-11-14", blocked_by=["P"], late=True)
    ruler, milestone, p, a, b, unscheduled, u = chart([task("U"), planned, actual, both])
    assert "demo" in plain(ruler) and "11-10" in plain(ruler)
    assert "Release" in plain(milestone) and "░" * 11 in plain(milestone)
    assert plain(p)[32:37] == "░░░ │"
    assert " ██ " in plain(a)
    assert plain(b)[32:39] == "░░██▌░░"
    assert (" ⇠P", "yellow") in b.segments and (" late", "red") in b.segments
    assert "unscheduled" in plain(unscheduled) and u.task_id == "U"
    assert plain(u).index("│") == 36


@pytest.mark.parametrize(("zoom", "cells", "marker"), [("day", 12, 12), ("week", 4, 4), ("month", 1, 1)])
def test_zoom_pan_and_clipping(zoom: str, cells: int, marker: int) -> None:
    task_row = task("P", planned_start="2026-11-10", planned_end="2026-11-13")
    row = plain(chart([task_row], zoom=zoom)[-1])[32:]
    assert row.startswith("░" * cells) and row[marker] == "│"
    panned = chart([task_row], zoom=zoom, start=ORIGIN + timedelta(days=8))
    assert "░" not in plain(panned[-1]) and "│" not in plain(panned[-1])


@pytest.mark.parametrize("width", [0, 1, 3, 11, 50])
def test_narrow_gantt(width: int) -> None:
    lines = chart([task("E", state="failed", actual_start="2026-11-11")], width=width)
    assert all(len(plain(line)) == width for line in lines)


def test_fit_window_picks_finest_zoom_covering_all_dates() -> None:
    # Real data: a fixed "week from today-7" window hid three weeks of finished tasks.
    today = date(2026, 11, 24)
    rows = [{"id": "A", "actual_start": "2026-11-06", "actual_end": "2026-11-07"},
            {"id": "B", "planned_start": "2026-11-20", "planned_end": "2026-11-30"}]
    zoom, start = fit_window([{"project": "p", "rows": rows, "milestones": []}], width=150, today=today)
    grid = 150 - label_width(150)
    assert zoom == "day" and start == date(2026, 11, 5)
    assert ((date(2026, 11, 30) - start).days + 1) * 3 <= grid
    wide = [{"id": "C", "actual_start": "2026-01-01", "actual_end": "2026-01-02"}]
    zoom, start = fit_window([{"project": "p", "rows": rows + wide, "milestones": []}], width=150, today=today)
    assert zoom == "month" or zoom == "week"
    zoom, start = fit_window([{"project": "p", "rows": [], "milestones": []}], width=150, today=today)
    assert zoom == "day" and start <= today

