"""Task page projections. Event numbers are one-based journal line numbers."""

import ast
from dataclasses import dataclass, field
from datetime import datetime
import json
import re

from textual.content import Content

from orch.config import Config
from orch.runner import check_status
from orch.states import State
from orch.tui.data import Row
from orch.tui.view import light
from orch.workers.codex import display_command  # re-exported for the TUI pages


PHASE_INDEX = {"preparing": 0, "coding": 1, "fixing": 1, "building": 2, "testing": 2, "checking": 2,
               "auto_review": 3, "awaiting_review": 3, "review_passed": 4, "awaiting_human": 4, "approved": 4}


def overview_phases(config: Config, task: Row, detail: Row | None) -> tuple[Content, Content]:
    state = task["state"]
    meta = detail["meta"] if detail else {}
    number = task.get("round", meta.get("round"))
    heading = f" {state}"
    if number:
        heading += f" · round {number}"
    fixes = 0
    if detail and number and number == meta.get("round"):
        fixes = sum(event["type"] == "state" and event.get("to") == "fixing" and event.get("round") == number
                    for event in detail["events"])
        fixes = max(fixes, meta.get("fix_rounds", 0))
    if state == "fixing":
        fixes = max(1, fixes)
    fix = f"fix {fixes}/{config.limits.max_fix_rounds}"
    if fixes:
        heading += f" · {fix}"
    current = PHASE_INDEX.get(state)
    if current is None:
        return Content(heading), Content(heading)

    project = config.projects.get(task["project"])
    verify = meta.get("validation_mode") == "agent+verify" or (project and project.validation == "agent+verify")
    phases = ("prepare", "code", "verify" if verify else "check", "review")
    requested = detail.get("requested_checks", []) if detail else []
    skip_checks = current != 2 and project is not None and not project.checks_for(requested)
    ascii_mode = config.tui.glyphs == "ascii"
    done, active, future, skipped = ("v", "*", "o", "-") if ascii_mode else ("✓", "●", "○", "–")
    separator = Content(" -- " if ascii_mode else " ── ")

    def render(bright: bool) -> Content:
        parts = []
        for index, label in enumerate(phases):
            suffix = ""
            if index == 2 and skip_checks:
                mark, style = skipped, "dim"
            elif index < current:
                mark, style = done, "dim green"
            elif index == current:
                color = "orange" if state == "fixing" else "green"
                mark, style = active, ("bold " if bright else "dim ") + color
                if state == "fixing":
                    suffix = f" ({fix})"
            else:
                mark, style = future, "dim"
            parts.append(Content.assemble(label + " ", (mark, style), suffix))
        return Content.assemble(heading + "\n", separator.join(parts))

    return render(True), render(False)


@dataclass
class DiffFile:
    path: str
    lines: list[str] = field(default_factory=list)
    additions: int = 0
    deletions: int = 0


def _git_path(path: str) -> str:
    path = path.rstrip("\t")
    if path.startswith('"'):
        try:
            path = ast.literal_eval(path).encode("latin1").decode("utf-8", errors="replace")
        except (SyntaxError, ValueError):
            pass
    return path


def parse_diff(text: str, stat: str = "") -> list[DiffFile]:
    files: list[DiffFile] = []
    current = None
    in_hunk = False
    remaining = 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            # Header-only changes (mode, binary, rename) may have no +++ line.
            match = re.search(r' (b/.*|"b/.*")$', line)
            current = DiffFile(_git_path(match[1]).removeprefix("b/") if match else line[11:])
            files.append(current)
            in_hunk = False
        if current is None:
            continue
        if hunk := re.match(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line):
            in_hunk = True
            remaining = int(hunk[1] or 1) + int(hunk[2] or 1)
        elif in_hunk and line.startswith("\\"):
            pass  # Git's "No newline at end of file" annotation.
        elif in_hunk:
            if remaining <= 0:
                continue  # format-patch appends a mail signature after its last hunk.
            remaining -= 2 if line.startswith(" ") else 1
            current.additions += int(line.startswith("+"))
            current.deletions += int(line.startswith("-"))
        if not in_hunk and line.startswith(("+++ ", "--- ")):
            path = _git_path(line[4:])
            if path != "/dev/null":
                current.path = path[2:]
        current.lines.append(line)
    # Git shortens paths and scales the +/- graph in --stat. Use matching
    # hunk counts for exact totals and keep header-only/binary files selectable.
    by_path = {f.path: f for f in files}
    ordered = []
    for line in stat.splitlines():
        path, sep, changes = line.strip().rpartition(" | ")
        if sep:
            item = by_path.pop(_git_path(path), None)
            if item is not None:
                ordered.append(item)
            elif not files:
                ordered.append(DiffFile(path, additions=changes.count("+"), deletions=changes.count("-")))
    return ordered + list(by_path.values())


def diff_segments(item: DiffFile) -> list[tuple[str, str]]:
    result = []
    in_hunk = False
    for line in item.lines:
        if line.startswith("@@"):
            in_hunk = True
            style = "cyan"
        elif not in_hunk:
            style = "bold"
        else:
            style = "green" if line.startswith("+") else "red" if line.startswith("-") else ""
        result.append((line + "\n", style))
    return result


def timestamp(event: Row) -> float | None:
    try:
        return datetime.fromisoformat(event["ts"]).timestamp()
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return None


def local_time(event: Row) -> str:
    stamp = timestamp(event)
    return datetime.fromtimestamp(stamp).strftime("%H:%M:%S") if stamp is not None else "—"


def failed(event: Row) -> bool:
    if event.get("type") == "check":
        return check_status(event) == "failed"
    return (event.get("ok") is False or event.get("exit") not in (None, 0)
            or event.get("type") == "error" or event.get("to") == "failed"
            or event.get("verdict") in {"fail", "changes_requested"})




def summary(event: Row) -> str:
    kind = event.get("type")
    if kind == "state":
        return f"{event.get('from') or 'start'} → {event.get('to', '?')}"
    if kind == "check":
        return " ".join(filter(None, [event.get("name"), check_status(event)]))
    if kind == "agent_event":
        if event.get("kind") == "command":
            exit_code = event.get("exit")
            return f"$ {display_command(event.get('cmd', ''))}" + (
                f" (exit {exit_code})" if exit_code is not None else "")
        if event.get("kind") == "file_change":
            return "changed " + ", ".join(event.get("paths", []))
    for key in ("message", "msg", "action", "verdict", "reason", "model", "path", "kind", "warning"):
        if event.get(key):
            return str(event[key])
    return " ".join(f"{k}={v}" for k, v in event.items() if k not in {"type", "ts", "round", "task"})


@dataclass
class TimelineRow:
    round: int
    time: str
    label: str
    duration: float | None
    style: str
    blocks: int = 0
    waiting: bool = False  # idle time (queue / review / approval), not work
    capped: bool = False   # bar longer than the scale; drawn full width with a marker
    is_state: bool = False


# States in which nobody is working on the task; they must not set the bar scale,
# otherwise one night of waiting for approval squashes every work bar to a block.
IDLE_STATES = {"queued", "changes_requested", "awaiting_review", "review_passed", "awaiting_human"}


def human_duration(seconds: float | None, *, separator: str = "") -> str:
    if seconds is None:
        return ""
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{separator}{seconds:02d}s" if minutes < 10 and seconds else f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h{separator}{minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d{separator}{hours:02d}h"


def timeline_rows(events: list[Row], width: int) -> list[TimelineRow]:
    rows = []
    phases = {"agent_turn": "coding", "check": "checking", "review": "awaiting_review",
              "human": "awaiting_human", "recovery": "fixing", "error": "failed"}
    previous_state = None
    previous_ts = None
    stamps = []
    number = 0
    for event in events:
        kind = event.get("type")
        stamp = timestamp(event)
        if stamp is not None:
            stamps.append(stamp)
        number = event.get("round", number) or 0
        if kind not in phases and kind != "state":
            continue
        duration = event.get("duration_s")
        phase = event.get("to") if kind == "state" else phases[kind]
        style = light({"state": phase}, animation=False)[1] if phase in State._value2member_map_ else "dim"
        label = summary(event)
        if kind != "state":
            label = f"{kind} {label}".strip()
        row = TimelineRow(number, local_time(event), label, duration, "red" if failed(event) else style)
        row.is_state = kind == "state"
        if row.is_state and phase in IDLE_STATES:
            row.waiting, row.style = True, "dim"
        if kind == "state":
            if previous_state and previous_state.duration is None and previous_ts is not None and stamp is not None:
                previous_state.duration = max(0, stamp - previous_ts)
            previous_state, previous_ts = row, stamp
        rows.append(row)
    # Scale against working time only (state rows that are not idle); fall back to the
    # longest duration when everything recorded so far is idle.
    total = sum(r.duration or 0 for r in rows if r.is_state and not r.waiting)
    total = total or max((r.duration or 0 for r in rows), default=0)
    if total:
        for row in rows:
            if row.duration:
                blocks = max(1, round(width * row.duration / total))
                row.capped = blocks > width
                row.blocks = min(blocks, width)
    return rows


def log_rows(events: list[Row], final: str = "") -> list[str]:
    lines = []
    for event in events:
        kind = event.get("type")
        if kind == "check" or (kind == "agent_event" and event.get("kind") in {
            "command", "file_change", "error"
        }):
            label = kind if kind != "agent_event" else event["kind"]
            lines.append(f"{local_time(event)}  r{event.get('round', '–')}  {label}  {summary(event)}")
    if final:
        lines.extend(["", final])
    return lines


def filtered_events(events: list[Row], types: set[str] | None) -> list[tuple[int, Row]]:
    return [(line, event) for line, event in enumerate(events, 1)
            if types is None or event.get("type") in types]


def report_names(detail: Row) -> list[str]:
    names = ["report.md"] if detail.get("report") is not None else []
    names.extend("rounds/" + name for name in detail["rounds"] if name.endswith(".final.md"))
    names.extend("reviews/" + name for name in detail["reviews"])
    note = next((e.get("path") for e in reversed(detail["events"]) if e.get("type") == "handoff"), None)
    if note:
        names.append(note)
    return names


def full_event(event: Row) -> str:
    return json.dumps(event, indent=2, ensure_ascii=False)

