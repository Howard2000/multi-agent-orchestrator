"""Durable approval notes and compact newcomer briefings."""

from datetime import date, datetime, timezone
from pathlib import Path
import re
from typing import Any

from orch import open_issues
from orch.config import Config
from orch.events import TurnUsage
from orch.plan.progress import ProjectProgress
from orch.states import TERMINAL
from orch.store import TaskRecord, TaskStore


def write_task_note(config: Config, record: TaskRecord, *, diffstat: str) -> Path | None:
    project = config.project(record.meta["project"])
    path = project.notes_dir / f"{record.id}.md"
    if path.exists():
        return None
    spec = record.spec()
    events = record.events.read()
    approval: dict[str, Any] = next((e for e in reversed(events)
                                    if e.get("type") == "human" and e.get("action") in {"approve", "mark_merged"}), {})
    usage = TurnUsage()
    turns = [usage.normalize(e) for e in events if e.get("type") == "agent_turn"]
    tokens_in = sum(e.get("tokens_in", 0) for e in turns)
    tokens_out = sum(e.get("tokens_out", 0) for e in turns)
    fix_rounds = sum(e.get("type") == "state" and e.get("to") == "fixing" for e in events)
    profile = record.meta.get("profile", "unknown")
    model = turns[-1].get("model") if turns else None
    if model is None and profile in config.profiles:
        model = config.profiles[profile].model_label
    lines = [f"# {record.id}: {spec.title}", "",
             f"- milestone: {spec.milestone or '-'} / state: {record.state.value} / "
             f"commit: {approval.get('commit', record.meta.get('commit', '-'))} / "
             f"base branch: {record.meta.get('base_branch', project.base_branch)} / "
             f"merged into base: {'yes' if approval.get('merged', record.meta.get('merged')) else 'no'} / "
             f"approved: {approval.get('ts', '-')}",
             f"- rounds: {record.round}, fix rounds: {fix_rounds}, "
             f"review rounds: {record.meta.get('review_rounds', 0)}; "
             f"tokens in/out: {tokens_in}/{tokens_out}; profile/model: {profile}/{model or '-'}",
             "", "## Changes", "", "```text", diffstat.rstrip(), "```", "", "## Review", ""]
    reviews = [(int(match[1]), file) for file in (record.dir / "reviews").glob("r*.md")
               if (match := re.fullmatch(r"r(\d+)\.md", file.name))]
    if not reviews:
        lines.append("None")
    for number, file in sorted(reviews):
        lines.extend([f"### Round {number}", "", file.read_text(encoding="utf-8-sig"), ""])
    final_path = record.dir / "rounds" / f"r{record.round}.final.md"
    final = final_path.read_text(encoding="utf-8-sig") if final_path.exists() else "None"
    if len(final) > 4000:
        final = final[:4000] + "\n\n_[Truncated after 4000 characters.]_"
    notes = record.dir / "planner_notes.md"
    decisions = notes.read_text(encoding="utf-8-sig") if notes.exists() else "_Not recorded._"
    lines.extend(["", "## Worker report", "", final, "", "## Decisions", "", decisions, ""])
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write("\n".join(lines))
    except FileExistsError:
        return None
    record.events.append("handoff", path=str(path))
    return path


def _cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def render_briefing(progress: ProjectProgress, config: Config, *, recent: int = 5) -> str:
    project = config.project(progress.project)
    records = {r.id: r for r in TaskStore(config.server.data_dir).list()
               if r.meta["project"] == progress.project}
    lines = [f"# Handoff: {progress.project}", "", f"- Plan: {project.plan_path}",
             f"- Tasks: {project.tasks_dir}", f"- Notes: {project.notes_dir}", "", "## Milestones", ""]

    def table(headers: list[str], rows: list[list[object]]) -> None:
        if not rows:
            lines.extend(["None", ""])
            return
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("| " + " | ".join("---" for _ in headers) + " |")
        lines.extend("| " + " | ".join(_cell(cell) for cell in row) + " |" for row in rows)
        lines.append("")

    milestones: list[list[object]] = []
    for milestone in progress.milestones:
        members = [t for t in progress.tasks if t.milestone == milestone.id]
        merged_count = sum(t.state == "merged" for t in members)
        late = any(t.late for t in members) or (milestone.due is not None
                and milestone.due <= date.today() and merged_count < len(members))
        milestones.append([f"{milestone.id}: {milestone.title}", f"{merged_count}/{len(members)}",
                           milestone.due.isoformat() if milestone.due else "-", "late" if late else "-"])
    table(["Milestone", "Merged/total", "Due", "Flags"], milestones)
    preview = open_issues.preview(open_issues.collect(records))
    lines.extend(["## " + open_issues.summary(preview, {t.id: t.milestone for t in progress.tasks}), ""])
    lines.extend(["## In progress", ""])
    table(["ID", "Title", "State", "Round"], [
        [t.id, t.title, t.state, records[t.id].round] for t in progress.tasks
        if t.id in records and t.state not in TERMINAL])
    lines.extend(["## Ready next", ""])
    table(["ID", "Title"], [[t.id, t.title] for t in progress.tasks if t.ready])
    lines.extend(["## Blocked", ""])
    table(["ID", "Title", "Blockers"], [
        [t.id, t.title, ", ".join(t.blocked_by)] for t in progress.tasks if t.blocked_by])
    lines.extend(["## Late", ""])
    table(["ID", "Title", "Planned end"], [
        [t.id, t.title, t.planned_end] for t in progress.tasks if t.late])
    lines.extend(["## Warnings", "", *(f"- {w}" for w in progress.warnings)]
                 if progress.warnings else ["## Warnings", "", "None"])
    lines.extend(["", "## Recent decisions", ""])
    merged = [t for t in progress.tasks if t.state == "merged" and t.actual_end is not None
              and (project.notes_dir / f"{t.id}.md").is_file()]

    def ended(task_id: str, timestamp: datetime | None) -> tuple[datetime, str]:
        assert timestamp is not None
        return timestamp.replace(tzinfo=timezone.utc) if timestamp.tzinfo is None else timestamp, task_id

    merged.sort(key=lambda t: ended(t.id, t.actual_end), reverse=True)
    for task in merged[:max(0, recent)]:
        text = (project.notes_dir / f"{task.id}.md").read_text(encoding="utf-8-sig")
        # The generated Decisions section is last, so preserve any headings inside planner notes.
        _, separator, decisions = text.rpartition("\n## Decisions\n")
        lines.extend([f"### {task.id}: {task.title}", "",
                      decisions.strip() if separator else "_Not recorded._", ""])
    if not merged or recent <= 0:
        lines.append("None")
    return "\n".join(lines).rstrip() + "\n"
