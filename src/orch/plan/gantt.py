"""Read-only, portable projections of project progress."""

import csv
from dataclasses import asdict, dataclass
from datetime import date, timedelta
import io
import json
import re

from orch.plan.model import PlanError
from orch.plan.model import Milestone
from orch.plan.progress import ProjectProgress
from orch.states import TERMINAL


@dataclass
class GanttRow:
    id: str
    title: str
    milestone: str | None
    state: str
    planned_start: date | None
    planned_end: date | None
    actual_start: date | None
    actual_end: date | None
    depends_on: list[str]
    ready: bool
    late: bool
    blocked_by: list[str]


def gantt_rows(progress: ProjectProgress, *, today: date | None = None) -> list[GanttRow]:
    today = today or date.today()
    rows: list[GanttRow] = []
    for task in progress.tasks:
        actual_start = task.actual_start.date() if task.actual_start else None
        actual_end = None
        if actual_start is not None:
            if task.actual_end is not None:
                actual_end = task.actual_end.date()
            elif task.state not in TERMINAL:
                actual_end = today
        rows.append(GanttRow(
            task.id, task.title, task.milestone, task.state, task.planned_start,
            task.planned_end - timedelta(days=1) if task.planned_end else None,
            actual_start, actual_end, list(task.depends_on), task.ready, task.late,
            list(task.blocked_by)))
    return rows


def to_json(progress: ProjectProgress, rows: list[GanttRow]) -> str:
    return json.dumps({"project": progress.project,
                       "milestones": [asdict(m) for m in progress.milestones],
                       "rows": [asdict(row) for row in rows]},
                      ensure_ascii=False, indent=2, default=date.isoformat) + "\n"


def _title(value: str) -> str:
    return " ".join(re.sub(r"[:;#\r\n]", " ", value).split())[:60]


def to_mermaid(progress: ProjectProgress, rows: list[GanttRow]) -> str:
    used: set[str] = set()

    def sid(value: str) -> str:
        base = re.sub(r"[^A-Za-z0-9_]", "_", value)
        result = base
        suffix = 2
        while result in used:
            result = f"{base}_{suffix}"
            suffix += 1
        used.add(result)
        return result

    lines = ["gantt", f"    title {_title(progress.project)}",
             "    dateFormat YYYY-MM-DD", "    axisFormat %m-%d"]
    milestone_ids = {m.id for m in progress.milestones}
    sections: list[tuple[Milestone | None, list[GanttRow]]] = [
        (m, [row for row in rows if row.milestone == m.id]) for m in progress.milestones]
    unassigned = [row for row in rows if row.milestone not in milestone_ids]
    if unassigned:
        sections.append((None, unassigned))
    unscheduled: list[str] = []
    for milestone, tasks in sections:
        title = _title(milestone.title) if milestone else "Unassigned"
        lines.append(f"    section {title}")
        if milestone and milestone.due:
            lines.append(f"    {title} due :milestone, m_{sid(milestone.id)}, {milestone.due}, 0d")
        for row in tasks:
            task_sid = sid(row.id)
            tags = []
            if row.state == "merged":
                tags.append("done")
            elif row.state not in TERMINAL and row.actual_start:
                tags.append("active")
            if row.late:
                tags.append("crit")
            prefix = ", ".join(tags) + ", " if tags else ""
            has_bar = False
            for kind, label, start, end in (
                ("p", f"{row.id} {_title(row.title)}", row.planned_start, row.planned_end),
                ("a", f"{row.id} actual", row.actual_start, row.actual_end),
            ):
                if start is not None:
                    # A terminal record without an end event has only a known start.
                    days = max(1, ((end or start) - start).days + 1)
                    lines.append(f"    {label} :{prefix}{kind}_{task_sid}, {start}, {days}d")
                    has_bar = True
            if not has_bar:
                unscheduled.append(row.id)
    if unscheduled:
        lines.append("    %% unscheduled: " + ", ".join(unscheduled))
    return "\n".join(lines) + "\n"


def to_csv(progress: ProjectProgress, rows: list[GanttRow], dialect: str) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    if dialect == "generic":
        writer.writerow(["id", "title", "milestone", "start", "end", "depends_on", "state",
                         "actual_start", "actual_end", "flags"])
        for row in rows:
            flags = ["ready"] if row.ready else []
            if row.blocked_by:
                flags.append("blocked:" + ",".join(row.blocked_by))
            if row.late:
                flags.append("late")
            writer.writerow([row.id, row.title, row.milestone, row.planned_start, row.planned_end,
                             ";".join(row.depends_on), row.state, row.actual_start, row.actual_end,
                             " ".join(flags)])
    elif dialect == "jira":
        count = max((len(row.depends_on) for row in rows), default=0)
        writer.writerow(["Issue Id", "Summary", "Issue Type", "Status", "Start date", "Due date",
                         "Parent Id", "Labels", "Description"] + ["Inward issue link (Blocks)"] * count)
        milestones = {m.id: index for index, m in enumerate(progress.milestones, 1)}
        tasks = {row.id: index for index, row in enumerate(rows, len(milestones) + 1)}
        for milestone in progress.milestones:
            writer.writerow([milestones[milestone.id], milestone.title, "Epic", "", "", milestone.due,
                             "", "", ""] + [""] * count)
        for row in rows:
            status = "Done" if row.state in TERMINAL else "To Do" if row.state == "planned" else "In Progress"
            labels = ["orch", row.id.replace(" ", "")]
            if row.state in {"failed", "abandoned"}:
                labels.append(f"orch-{row.state}")
            links = [tasks[dep] for dep in row.depends_on if dep in tasks]
            writer.writerow([tasks[row.id], row.title, "Task", status, row.planned_start, row.planned_end,
                             milestones.get(row.milestone or "", ""), " ".join(labels), f"orch task {row.id}"]
                            + links + [""] * (count - len(links)))
    else:
        raise PlanError(f"gantt: unknown CSV dialect {dialect!r}")
    return output.getvalue()
