from pathlib import Path

import pytest

from orch import rejections, stats
from orch.states import State
from orch.store import TaskRecord, TaskStore
from orch.taskspec import parse_task_text


def test_normalize_categories() -> None:
    assert rejections.normalize_categories([" Tests ", "SCOPE", "tests"]) == ["tests", "scope"]
    with pytest.raises(ValueError) as exc:
        rejections.normalize_categories(["unknown"])
    assert "'unknown'" in str(exc.value)
    assert ", ".join(rejections.CATEGORIES) in str(exc.value)


def test_headless_rejection_warnings() -> None:
    warnings: list[str] = []
    assert rejections.normalize_categories(["Tests", "unknown", "other"], warnings=warnings) == ["tests", "other"]
    assert rejections.normalize_categories([], warnings=warnings) == ["other"]
    assert rejections.normalize_lesson("One\nTwo", warnings=warnings) is None
    assert rejections.normalize_lesson("x" * 301, warnings=warnings) is None
    assert rejections.normalize_lesson("x" * 300, warnings=warnings) == "x" * 300
    assert len(warnings) == 4
    assert "unknown" in warnings[0] and "categories" in warnings[1]
    assert "lesson" in warnings[2] and "lesson" in warnings[3]


def test_normalize_lesson() -> None:
    assert rejections.normalize_lesson(" Cover \n\tthe edge case. ") == "Cover the edge case."
    assert rejections.normalize_lesson(" \t\n ") is None
    with pytest.raises(ValueError, match="300"):
        rejections.normalize_lesson("x" * 301)


def _task(store: TaskStore, task_id: str) -> TaskRecord:
    spec = parse_task_text(f"---\nid: {task_id}\nproject: demo\ntitle: Example\n---\nTask")
    record = store.create(spec, "quick")
    record.update(state=State.CHANGES_REQUESTED.value)
    return record


def test_summarize_track_categories_and_lessons(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    for task_id, lesson in (("T3", "Cover the edge case."), ("T1", " Cover\n the edge case. "), ("T2", None)):
        record = _task(store, task_id)
        record.events.append("review", verdict="changes_requested", categories=["tests"], lesson=lesson)
    record.events.append("review", verdict="changes_requested", categories=["tests", "tests"])
    record.events.append("review", verdict="pass", categories=["docs"], lesson="Ignore this.")
    scope = _task(store, "T4")
    scope.events.append("review", verdict="changes_requested", categories=["scope"], lesson="Keep changes in scope.")

    recurring, once = rejections.summarize(stats.collect(store, project="demo"), min_tasks=2)
    assert recurring == rejections.CategorySummary("tests", 4, ["T1", "T2", "T3"], True, ["Cover the edge case."])
    assert once == rejections.CategorySummary("scope", 1, ["T4"], False, ["Keep changes in scope."])
    assert rejections.suggest_rules([recurring, once], "Already covered: COVER\n THE EDGE CASE.") == []
    assert rejections.suggest_rules([recurring, once], "") == ["Cover the edge case."]


def test_legacy_or_malformed_categories(tmp_path: Path) -> None:
    record = _task(TaskStore(tmp_path), "T1")
    record.events.append("review", verdict="changes_requested", lesson="Check acceptance.")
    for categories in ("tests", [1], ["unknown"], ["tests", 1]):
        record.events.append("review", verdict="changes_requested", categories=categories, lesson=3)
    record.events.append("review", verdict="changes_requested", categories=["docs", "unknown"], lesson="Edit docs.")
    record.events.append("review", verdict="pass", lesson="Ignore this.")

    task = stats.task_stats(record)
    assert task.rejection_categories == {"uncategorized": 5, "docs": 1}
    assert task.lessons == ["Check acceptance.", "Edit docs."]
    summaries = {summary.category: summary for summary in rejections.summarize([task], min_tasks=1)}
    legacy = summaries[rejections.UNCATEGORIZED]
    docs = summaries["docs"]
    assert docs.recurring is True
    assert legacy.recurring is False
    assert legacy.lessons == ["Check acceptance."] and docs.lessons == ["Edit docs."]


def test_uncategorized_rejections_never_recur(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    for task_id in ("T1", "T2", "T3"):
        record = _task(store, task_id)
        record.events.append("review", verdict="changes_requested", lesson="Check acceptance.")

    summary, = rejections.summarize(stats.collect(store), min_tasks=2)
    assert summary == rejections.CategorySummary(
        rejections.UNCATEGORIZED, 3, ["T1", "T2", "T3"], False, ["Check acceptance."],
    )
    assert rejections.suggest_rules([summary], "") == []


def test_suggest_rules_ignores_uncategorized_even_if_recurring() -> None:
    summary = rejections.CategorySummary(rejections.UNCATEGORIZED, recurring=True, lessons=["x"])
    assert rejections.suggest_rules([summary], "") == []


def test_suggest_rules_deduplicates_across_categories() -> None:
    summaries = [
        rejections.CategorySummary("tests", recurring=True, lessons=["Cover the edge case."]),
        rejections.CategorySummary("correctness", recurring=True, lessons=["COVER  the edge case.", "Check bounds."]),
    ]
    assert rejections.suggest_rules(summaries, "") == ["Cover the edge case.", "Check bounds."]


@pytest.mark.parametrize(("before", "after"), [
    ("## Learned from reviews", "## Learned from reviews\n- New rule.\n"),
    ("## Learned from reviews\n\n## Other\n", "## Learned from reviews\n- New rule.\n\n## Other\n"),
    ("## Learned from reviews\n- Old rule.\n\n## Other", "## Learned from reviews\n- Old rule.\n- New rule.\n\n## Other"),
])
def test_insert_rules_in_existing_section(before: str, after: str) -> None:
    assert rejections.insert_rules(before, ["New rule."]) == after
