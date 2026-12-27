"""Deterministic Markdown review documents and their task-local delivery records."""

from dataclasses import dataclass
import hashlib
from io import BytesIO
from pathlib import Path, PurePosixPath
import re

from orch import open_issues, rejections
from orch.config import Config, Project
from orch.pipeline import acceptance_statuses
from orch.plan.model import PlanError, load_plan
from orch.runner import check_status
from orch.states import State
from orch.store import StoreError, TaskRecord, TaskStore
from orch.taskspec import TaskSpecError
from orch.worktree import Worktree, WorktreeError, diff, diff_files, glob_match


MAX_FIXED_BYTES = 200 * 1024
_CARRIED_GUIDE = (
    "On pass, optionally answer each carried issue with an id in `carried`. Give a nonempty reason. "
    "Use resolved for a fix and not_applicable only if the problem does not exist or no longer exists. "
    "Not part of this task means open. Unanswered issues stay open. Omit carried for changes_requested."
)


class PackError(Exception):
    """A review document could not be prepared."""


@dataclass(frozen=True)
class Pack:
    text: str
    sections: dict[str, int]
    omitted: list[str]
    author_included: bool
    path: Path
    carried: list[open_issues.CarriedIssue]


def _issue_targets(config: Config, record: TaskRecord) -> list[str]:
    project = config.project(record.meta["project"])
    try:
        plan = load_plan(project.plan_path)
        if plan.project != project.name or not plan.items:
            return []
        item = next((entry for entry in plan.items if entry.id == record.id), None)
        milestone = open_issues.milestone_for(item, record)
    except (PlanError, TaskSpecError, RecursionError):
        return []
    if milestone is None:
        return []
    store = TaskStore(config.server.data_dir)
    targets = []
    for item in plan.items:
        if item.id == record.id or item.milestone != milestone:
            continue
        try:
            if store.exists(item.id) and store.load(item.id).state == State.MERGED:
                continue
        except (StoreError, KeyError, TypeError, ValueError):
            continue
        targets.append(f"- {item.id}: {item.title}" if item.title else f"- {item.id}")
    return targets


def _instructions(config: Config, record: TaskRecord, wt: Worktree, include_author: bool) -> str:
    parts = [
        f"You review one task's change for project {record.meta['project']}. "
        "As reviewer, you may only read files. The orchestrator reports validation results below. "
        "Judge whether the change is correct and complete against the task description.",
        f"Worktree: {wt.path}\n"
        f"Review rounds used: {record.meta.get('review_rounds', 0)} / {config.limits.max_review_rounds} (headless limit)",
    ]
    if not include_author:
        parts.append("The author's summary exists and was withheld from this review.")
    parts.append(
        'Reply with only this JSON object: {"verdict": "pass" | "changes_requested", '
        '"comments": str, "notes": str, "categories": [str], "lesson": str, '
        '"open_issues": [{"for": str | null, "text": str}], '
        '"carried": [{"id": str, "status": "resolved" | "not_applicable" | "open", "reason": str}]}. '
        "For changes_requested, comments must be non-empty "
        "and include all requested changes at once. For pass, notes must be non-empty and "
        "include decisions and reasons, along with any dropped alternatives. "
        "Categories must be non-empty for changes_requested and empty for pass. "
        "For changes_requested, lesson is an optional single-sentence rule (at most 300 characters), "
        "general enough to prevent the same kind of rejection in future tasks of this project, or \"\". "
        "Use an empty lesson for pass."
    )
    parts.append(
        "Use the optional `open_issues` list to leave notes for later tasks on pass. "
        "For changes_requested, omit it or use [] and put all requested fixes in comments. "
        f"Give at most {open_issues.MAX_ISSUES} notes, each with nonempty `text` of at most {open_issues.MAX_TEXT} characters. "
        "Set `for` to a task id to reach it even without a dependency. "
        "Omit `for` or use null to reach only direct dependents.\n"
        "Unfinished tasks in this milestone (possible `for` values):\n"
        + "\n".join(_issue_targets(config, record) or ["- None listed."])
    )
    parts.append(
        "Rejection categories:\n"
        + "\n".join(f"- {name}: {rejections.CATEGORY_HELP[name]}" for name in rejections.CATEGORIES)
    )
    parts.append(_CARRIED_GUIDE)
    return "\n\n".join(parts)


def _line_endings_changed(raw: bytes) -> bool:
    """Compare removed and added line endings within each replacement before normalizing the diff."""
    lines = BytesIO(raw)
    # Skip file headers, including --- and +++. Binary patches have no hunks.
    for line in lines:
        if line.startswith(b"@@ "):
            break
    removed = bytearray()
    added = bytearray()

    def changed() -> bool:
        if not removed or not added:
            return False
        if len(removed) == len(added):
            return removed != added
        return set(removed) != set(added)

    for line in lines:
        if line.startswith(b"-"):
            removed.append(line.endswith(b"\r\n"))
        elif line.startswith(b"+"):
            added.append(line.endswith(b"\r\n"))
        elif line.startswith(b"\\"):
            # Git writes a synthetic newline before its "No newline" marker.
            if added:
                added.pop()
            elif removed:
                removed.pop()
        else:
            if changed():
                return True
            removed.clear()
            added.clear()
    return changed()


def _covered(path: str, hints: list[str]) -> bool:
    file = PurePosixPath(path.casefold())
    for hint in hints:
        pattern = PurePosixPath(hint.replace("\\", "/"))
        if file.is_relative_to(str(pattern).casefold()) or glob_match(path, pattern.as_posix()):
            return True
    return False


def _evidence(project: Project, record: TaskRecord, events: list[dict], patches: list[bytes]) -> str:
    current = [event for event in events if event.get("round") == record.round]
    lines = []
    for event in current:
        if event["type"] == "check":
            status = check_status(event)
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
            label = "Audit before rework" if event.get("before_rework") else "Audit"
            lines.append(f"- {label}: {result}, ignored {len(event.get('ignored', []))} validation outputs")
    for event in events:
        if event["type"] == "error" and event.get("reason") == "prepare_interrupted":
            affected = ", ".join(event["paths"])
            lines.append(f"- Interrupted preparation (prepare_interrupted) in round {event['round']} changed {affected}.")
        if event["type"] == "human" and event.get("action") == "accept_dependencies":
            names = ", ".join(event["inputs"])
            lines.append(f"- Changed dependency inputs {names} accepted by {event['by']} in round {event['round']}.")
    acceptance = list(acceptance_statuses(record, current))
    for name, status in acceptance:
        lines.append(f"- Acceptance check {name}: {status}")
    named = {name for name, _ in acceptance}
    for check in project.check_list():
        if check.run == "requested" and check.name not in named:
            lines.append(f"- Check {check.name}: not requested (add `check: {check.name}` to acceptance)")
    for event in events:
        if event["type"] != "check" or not (first := event.get("first_failure")):
            continue
        lines.append(f"- Round {event.get('round')}, {event.get('name')} {check_status(event)}. "
                     f"First failure: exit={first.get('exit')}, log={first.get('log_path')}")
        for issue in first.get("issues", [])[:5]:
            location = issue.get("file", "")
            if issue.get("line") is not None:
                location += f":{issue['line']}"
            lines.append(f"  - {location} {issue.get('code', '')}: {issue.get('msg', '')}")
    for event in reversed(current):
        if event["type"] == "state" and event.get("to") == "awaiting_review":
            lines.append(f"- awaiting_review: reason={event.get('reason') or '(none)'}, "
                         f"over_budget={event.get('over_budget', False)}")
            break
    failed = sorted({event.get("name", "?") for event in events if event["type"] == "check"
                     and 0 < event.get("round", 0) < record.round and event.get("ok") is False})
    lines.append(f"- Earlier rounds: {max(0, record.round - 1)}. Failed checks: {', '.join(failed) or 'none'}.")
    hints = record.spec().files_hint
    outside: list[str] = []
    endings = []
    for raw in patches:
        name = _diff_name(raw.partition(b"\n")[0].decode("utf-8", errors="replace"))
        if hints:
            renamed = re.findall(rb"^rename (?:from|to) (.+)$", raw, re.MULTILINE)
            paths = [p.decode("utf-8", errors="replace") for p in renamed] or [name]
            outside.extend(path for path in paths if not _covered(path, hints))
        if _line_endings_changed(raw):
            endings.append(name)
    if outside:
        lines.extend(["", "### Outside the files hint", "", "Does the task need these changes?", ""])
        lines.extend(f"- {path}" for path in sorted(outside))
    if endings:
        lines.extend(["", "### Line endings changed", ""])
        lines.extend(f"- {name}" for name in endings)
    return "\n".join(lines)


def _diff_name(patch: str) -> str:
    header = patch.split("\n", 1)[0]
    # A path can itself contain spaces or " b/". Only collapse identical halves.
    match = re.fullmatch(r"diff --git a/(.+) b/\1", header)
    return match[1] if match else header


def _changes(stat: str, patches: list[bytes], limit: int) -> tuple[str, list[str]]:
    included = []
    omitted: list[tuple[str, int]] = []
    for raw in patches:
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
            include_author: bool, issues: list[open_issues.CarriedIssue]) -> tuple[str, dict[str, int], list[str]]:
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
    exclude = set(record.meta.get("validation_outputs", []))
    artifacts = record.meta.get("artifact_paths", project.artifact_paths)
    patches = diff_files(wt, exclude=exclude, artifact_paths=artifacts)
    add("evidence", _evidence(project, record, events, patches))
    if previous := record.meta.get("review_comments_path"):
        add("previous comments", _optional_text(Path(previous)))
    if include_author:
        final = _optional_text(record.round_path(record.round, "final.md"))
        if final.strip():
            add("author", "### Author's own statement (not verified)\n\n" + final)

    if issues:
        remaining = min(open_issues.MAX_BYTES, MAX_FIXED_BYTES - sum(sections.values()))
        hint = "\n\nCheck whether each issue has been handled or no longer applies."
        overhead = len("## Carried issues\n\n\n\n") + len(hint)
        path = record.dir / "carried.md"
        body = open_issues.render(issues, path=path, limit=remaining - overhead)
        if body:
            add("carried issues", body + hint)
        else:
            # Even a full fixed pack can point to the notes by shortening the guidance.
            guide = ("On pass give reasons. Out of scope means open. Use not_applicable only for absent problems. "
                     f"{len(issues)} issues omitted. See ")
            for location in (str(path), "carried.md in the task directory"):
                compact = guide + location
                delta = len(compact.encode("utf-8")) - len(_CARRIED_GUIDE)
                if delta <= remaining:
                    parts[0] = parts[0].removesuffix(_CARRIED_GUIDE + "\n\n") + compact + "\n\n"
                    sections["instructions"] += delta
                    break

    if sum(sections.values()) > MAX_FIXED_BYTES:
        sizes = ", ".join(f"{name}={size}" for name, size in sections.items())
        raise PackError(f"Fixed review sections exceed {MAX_FIXED_BYTES} bytes ({sizes}). Review manually.")

    stat = diff(wt, stat=True, exclude=exclude, artifact_paths=artifacts).replace("\r\n", "\n")
    changes, omitted = _changes(stat, patches, config.planner.max_diff_kb * 1024)
    add("diff", changes)
    return "".join(parts), sections, omitted


def review_pack(config: Config, record: TaskRecord, wt: Worktree, *, include_author: bool = False) -> Pack:
    """Prepare and record the exact review text, reusing an unchanged latest delivery."""
    try:
        events = record.events.read({"check", "audit", "state", "pack", "human", "error"})
        issues = open_issues.received(TaskStore(config.server.data_dir), record, events)
        text, sections, omitted = _render(config, record, wt, events, include_author, issues)
        author_included = "author" in sections
        path = _save(record, text, sections, omitted, author_included, events)
    except (OSError, UnicodeError, WorktreeError) as exc:
        raise PackError(f"{record.dir}: {exc}") from exc
    return Pack(text, sections, omitted, author_included, path, issues)
