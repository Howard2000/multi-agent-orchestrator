"""Summarize review rejections and suggest rules from reviewer-provided lessons."""

from collections.abc import Iterable
from dataclasses import dataclass, field
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from orch.stats import TaskStats


CATEGORIES: tuple[str, ...] = (
    "requirements", "correctness", "tests", "scope", "conventions", "encoding", "build", "docs", "other",
)
CATEGORY_HELP = {
    "requirements": "An acceptance item was missed or misread.",
    "correctness": "A bug or wrong logic.",
    "tests": "Tests are missing, weak or wrong.",
    "scope": "Unrequested changes or files outside scope.",
    "conventions": "Naming, style or project idioms.",
    "encoding": "BOM, line endings or charset.",
    "build": "Build or config files.",
    "docs": "Comments, docs or messages.",
    "other": "A reason outside the categories above.",
}
UNCATEGORIZED = "uncategorized"
RULES_HEADING = "## Learned from reviews"


def normalize_categories(values: Iterable[str], *, warnings: list[str] | None = None) -> list[str]:
    categories: dict[str, None] = {}
    for value in values:
        category = value.strip().lower() if isinstance(value, str) else ""
        if category not in CATEGORIES:
            if warnings is None:
                raise ValueError(f"unknown rejection category {value!r}. Valid categories: {', '.join(CATEGORIES)}")
            warnings.append(f"Unknown rejection category {value!r} replaced with other")
            category = "other"
        categories[category] = None
    if not categories and warnings is not None:
        warnings.append("Missing rejection categories replaced with other")
        return ["other"]
    return list(categories)


def normalize_lesson(text: str, *, warnings: list[str] | None = None) -> str | None:
    lesson = " ".join(text.split())
    if warnings is not None and text and text.splitlines() != [text]:
        warnings.append("Dropped lesson because it must be one line")
        return None
    if len(lesson) > 300:
        if warnings is not None:
            warnings.append("Dropped lesson longer than 300 characters")
            return None
        raise ValueError("lesson must be at most 300 characters after whitespace normalization")
    return lesson or None


@dataclass
class CategorySummary:
    category: str
    rejections: int = 0
    tasks: list[str] = field(default_factory=list)
    recurring: bool = False
    lessons: list[str] = field(default_factory=list)


def summarize(tasks: list["TaskStats"], *, min_tasks: int = 2) -> list[CategorySummary]:
    summaries: dict[str, CategorySummary] = {}
    for task in tasks:
        for category, count in task.rejection_categories.items():
            summary = summaries.setdefault(category, CategorySummary(category))
            summary.rejections += count
            if task.id not in summary.tasks:
                summary.tasks.append(task.id)
        for event in task.rejection_events:
            lesson = " ".join((event["lesson"] or "").split())
            if not lesson:
                continue
            for category in event["categories"]:
                lessons = summaries[category].lessons
                if len(lessons) < 10 and lesson not in lessons:
                    lessons.append(lesson)
    for summary in summaries.values():
        summary.tasks.sort()
        # "uncategorized" means no category was given, not a pattern.
        summary.recurring = summary.category != UNCATEGORIZED and len(summary.tasks) >= min_tasks
    return sorted(summaries.values(), key=lambda s: (not s.recurring, -len(s.tasks), -s.rejections, s.category))


def suggest_rules(summaries: Iterable[CategorySummary], existing_rules: str) -> list[str]:
    existing = " ".join(existing_rules.lower().split())
    suggestions = []
    seen: set[str] = set()
    for summary in summaries:
        if not summary.recurring or summary.category == UNCATEGORIZED:
            continue
        for lesson in summary.lessons:
            key = " ".join(lesson.lower().split())
            if key and key not in existing and key not in seen:
                suggestions.append(lesson)
                seen.add(key)
    return suggestions


def insert_rules(text: str, suggestions: list[str]) -> str:
    """Insert bullets at the end of the learned rules section, preserving surrounding text."""
    if not suggestions:
        return text
    newline = "\r\n" if "\r\n" in text else "\n"
    bullets = "".join(f"- {lesson}{newline}" for lesson in suggestions)
    heading = re.search(r"^ {0,3}##[ \t]+Learned from reviews(?:[ \t]+#+)?[ \t]*(?:\r?\n|$)", text, re.MULTILINE)
    if heading is None:
        separator = ""
        if text:
            separator = newline if text.endswith("\n") else newline * 2
        return text + separator + RULES_HEADING + newline + bullets

    next_section = re.compile(r"^ {0,3}#{1,2}(?:[ \t]|\r?$)", re.MULTILINE).search(text, heading.end())
    end = next_section.start() if next_section else len(text)
    if next_section:
        # Keep the blank lines separating the learned rules from the next heading.
        blank_lines = re.search(r"(?m)(?:^[ \t]*\r?\n)+\Z", text[heading.end():end])
        if blank_lines:
            end = heading.end() + blank_lines.start()
    separator = "" if text[:end].endswith("\n") else newline
    return text[:end] + separator + bullets + text[end:]
