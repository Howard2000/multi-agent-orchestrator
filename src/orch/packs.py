"""Deterministic Markdown review documents and their task-local delivery records."""

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re

from orch import rejections
from orch.config import Config
from orch.pipeline import acceptance_statuses
from orch.store import TaskRecord
from orch.worktree import Worktree, WorktreeError, diff, diff_files


MAX_FIXED_BYTES = 200 * 1024


class PackError(Exception):
    """A review document could not be prepared."""


@dataclass(frozen=True)
class Pack:
    text: str
    sections: dict[str, int]
    omitted: list[str]
    author_included: bool
    path: Path


def _instructions(config: Config, record: TaskRecord, wt: Worktree, include_author: bool) -> str:
    parts = [
        f"You review one task's change for project {record.meta['project']}. "
        "As reviewer, you may only read files. The orchestrator reports validation results below. "
        "Judge whether the change is correct and complete against the task description.",
        f"Worktree: {wt.path}\n"
        f"Review rounds used: {record.meta.get('review_rounds', 0)} / {config.limits.max_review_rounds}",
    ]
    if not include_author:
        parts.append("The author's summary exists and was withheld from this review.")
    parts.append(
        'Reply with only this JSON object: {"verdict": "pass" | "changes_requested", '
        '"comments": str, "notes": str, "categories": [str], "lesson": str}. '
        "For changes_requested, comments must be non-empty "
        "and include all requested changes at once. For pass, notes must be non-empty and "
        "include decisions and reasons, dropped alternatives, and open issues. "
        "Categories must be non-empty for changes_requested and empty for pass. "
        "For changes_requested, lesson is an optional single-sentence rule (at most 300 characters), "
        "general enough to prevent the same kind of rejection in future tasks of this project, or \"\". "
        "Use an empty lesson for pass."
    )
    parts.append(
        "Rejection categories:\n"
        + "\n".join(f"- {name}: {rejections.CATEGORY_HELP[name]}" for name in rejections.CATEGORIES)
    )
    return "\n\n".join(parts)


def _evidence(record: TaskRecord, events: list[dict]) -> str:
    current = [event for event in events if event.get("round") == record.round]
    lines = []
    for event in current:
        if event["type"] == "check":
            status = "passed" if event.get("ok") else "failed"
            lines.append(
                f"- Check {event.get('name', '?')}: {status}, exit={event.get('exit')}, "
                f"timed_out={event.get('timed_out', False)}, "
                f"errors={event.get('error_count', len(event.get('issues', [])))}"
            )
    if not lines:
        lines.append("- No checks ran.")
    for event in current:
        if event["type"] != "audit" or event.get("check") == "sandbox_preflight":
            continue
        if warning := event.get("warning"):
            lines.append(f"- Process-kill warning ({warning}): {event['cmd']}")
        else:
            result = "; ".join(event["violations"]) or "no violations"
            lines.append(f"- Audit: {result}, ignored {len(event.get('ignored', []))} validation outputs")
    for name, status in acceptance_statuses(record, current):
        lines.append(f"- Acceptance check {name}: {status}")
    for event in reversed(current):
        if event["type"] == "state" and event.get("to") == "awaiting_review":
            lines.append(f"- awaiting_review: reason={event.get('reason') or '(none)'}, "
                         f"over_budget={event.get('over_budget', False)}")
            break
    failed = sorted({event.get("name", "?") for event in events if event["type"] == "check"
                     and 0 < event.get("round", 0) < record.round and event.get("ok") is False})
    lines.append(f"- Earlier rounds: {max(0, record.round - 1)}. Failed checks: {', '.join(failed) or 'none'}.")
    return "\n".join(lines)


def _diff_name(patch: str) -> str:
    header = patch.split("\n", 1)[0]
    # A path can itself contain spaces or " b/". Only collapse identical halves.
    match = re.fullmatch(r"diff --git a/(.+) b/\1", header)
    return match[1] if match else header


def _changes(wt: Worktree, exclude: set[str], artifacts: list[str], limit: int) -> tuple[str, list[str]]:
    stat = diff(wt, stat=True, exclude=exclude, artifact_paths=artifacts).replace("\r\n", "\n")
    included = []
    omitted: list[tuple[str, int]] = []
    for raw in diff_files(wt, exclude=exclude, artifact_paths=artifacts):
        patch = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
        size = len(patch.encode("utf-8"))
        if size <= limit:
            included.append(patch)
            limit -= size
        else:
            omitted.append((_diff_name(patch), size))
    if not stat and not included and not omitted:
        return "No changes.", []
    parts = [f"~~~text\n{stat}~~~"]
    if included:
        parts.append("~~~diff\n" + "".join(included) + "~~~")
    if omitted:
        details = [f"- {name} ({size} bytes)" for name, size in omitted]
        parts.append("Omitted patches. Open these files in the worktree:\n" + "\n".join(details))
    return "\n\n".join(parts), [name for name, _ in omitted]


def _save(record: TaskRecord, text: str, sections: dict[str, int], omitted: list[str],
          author_included: bool, events: list[dict]) -> Path:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    for event in reversed(events):
        if (event["type"] == "pack" and event.get("role") == "reviewer"
                and event.get("round") == record.round):
            path = record.dir / event["path"]
            if event["sha256"] == digest and path.is_file():
                return path
            break

    directory = record.dir / "packs"
    directory.mkdir(exist_ok=True)
    n = 1
    while True:
        path = directory / f"r{record.round}.review.{n}.md"
        try:
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
            break
        except FileExistsError:
            n += 1
    record.events.append("pack", round=record.round, role="reviewer",
                         path=path.relative_to(record.dir).as_posix(), sha256=digest,
                         sections=sections, omitted=omitted, author_included=author_included)
    return path


def _optional_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""


def _render(config: Config, record: TaskRecord, wt: Worktree, events: list[dict],
            include_author: bool) -> tuple[str, dict[str, int], list[str]]:
    project = config.project(record.meta["project"])
    parts: list[str] = []
    sections: dict[str, int] = {}

    def add(name: str, body: str) -> None:
        if body.strip():
            part = f"## {name.capitalize()}\n\n{body}\n\n"
            parts.append(part)
            sections[name] = len(part.encode("utf-8"))

    add("instructions", _instructions(config, record, wt, include_author))
    add("task", (record.dir / "task.md").read_text(encoding="utf-8-sig"))
    rules = []
    for label, path in (("Standing rules", project.standing_rules),
                        ("Planner instructions", config.planner.instructions)):
        if path is not None:
            rule = path.read_text(encoding="utf-8-sig")
            if rule.strip():
                rules.append(f"### {label}\n\n{rule}")
    add("rules", "\n\n".join(rules))
    add("evidence", _evidence(record, events))
    if previous := record.meta.get("review_comments_path"):
        add("previous comments", _optional_text(Path(previous)))
    if include_author:
        final = _optional_text(record.round_path(record.round, "final.md"))
        if final.strip():
            add("author", "### Author's own statement (not verified)\n\n" + final)

    if sum(sections.values()) > MAX_FIXED_BYTES:
        sizes = ", ".join(f"{name}={size}" for name, size in sections.items())
        raise PackError(f"Fixed review sections exceed {MAX_FIXED_BYTES} bytes ({sizes}). Review manually.")

    changes, omitted = _changes(wt, set(record.meta.get("validation_outputs", [])),
                                record.meta.get("artifact_paths", project.artifact_paths),
                                config.planner.max_diff_kb * 1024)
    add("diff", changes)
    return "".join(parts), sections, omitted


def review_pack(config: Config, record: TaskRecord, wt: Worktree, *, include_author: bool = False) -> Pack:
    """Prepare and record the exact review text, reusing an unchanged latest delivery."""
    try:
        events = record.events.read({"check", "audit", "state", "pack"})
        text, sections, omitted = _render(config, record, wt, events, include_author)
        author_included = "author" in sections
        path = _save(record, text, sections, omitted, author_included, events)
    except (OSError, UnicodeError, WorktreeError) as exc:
        raise PackError(f"{record.dir}: {exc}") from exc
    return Pack(text, sections, omitted, author_included, path)
