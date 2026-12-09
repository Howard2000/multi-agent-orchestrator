from pathlib import Path

import pytest

from orch.taskspec import TaskSpecError, parse_task, parse_task_text


def test_valid_task(tmp_path: Path) -> None:
    path = tmp_path / "task.md"
    path.write_text('''---
id: T-0007
project: cpp-app
title: Fix scheduling
tags: [bugfix, scheduler-core]
profile: deep
files_hint: [src/engine/Engine.cpp]
acceptance:
  - build: pass
  - test: smoke
  - No timeout
unknown: ignored
---

## Background
Keep this markdown.
---
More body.

''', encoding="utf-8")
    task = parse_task(path)
    assert (task.id, task.project, task.title) == ("T-0007", "cpp-app", "Fix scheduling")
    assert task.tags == ["bugfix", "scheduler-core"]
    assert task.profile == "deep"
    assert task.files_hint == ["src/engine/Engine.cpp"]
    assert task.acceptance == [{"build": "pass"}, {"test": "smoke"}, "No timeout"]
    assert task.body == "## Background\nKeep this markdown.\n---\nMore body."
    assert task.source == path


def test_bom_crlf_and_defaults(tmp_path: Path) -> None:
    text = "\ufeff---\r\nid: T_1.2-a\r\nproject: demo\r\ntitle: Example\r\n---\r\n\r\nBody\r\n"
    task = parse_task_text(text)
    assert task.id == "T_1.2-a" and task.body == "Body"
    assert task.tags == [] and task.files_hint == [] and task.acceptance == []
    assert task.profile is None and task.source is None
    assert task.milestone is None and task.depends_on == []
    path = tmp_path / "bom.md"
    path.write_text(text, encoding="utf-8")
    assert parse_task(path).body == "Body"


@pytest.mark.parametrize("text", [
    "", "No frontmatter", "\n---\nid: T1\n---", "---\nid: T1",
    "---\n[broken\n---", "---\n[]\n---", "---\n---",
])
def test_invalid_frontmatter(tmp_path: Path, text: str) -> None:
    with pytest.raises(TaskSpecError, match="task.md"):
        parse_task_text(text, tmp_path / "task.md")


@pytest.mark.parametrize("missing", ["id", "project", "title"])
def test_required_fields(missing: str) -> None:
    fields = {"id": "T1", "project": "demo", "title": "Example"}
    del fields[missing]
    text = "---\n" + "\n".join(f"{key}: {value}" for key, value in fields.items()) + "\n---"
    with pytest.raises(TaskSpecError, match=missing):
        parse_task_text(text)


@pytest.mark.parametrize("task_id", ["../escape", "-leading", ".hidden", "space here", "a/b", "a\\b", "", "中文"])
def test_bad_id(task_id: str) -> None:
    with pytest.raises(TaskSpecError, match="id"):
        parse_task_text(f"---\nid: '{task_id}'\nproject: demo\ntitle: Example\n---")


@pytest.mark.parametrize("extra", ["tags: text", "files_hint: [123]", "acceptance: {}", "profile: []",
                                   "base_branch: ''", "base_branch: null", "base_branch: 42",
                                   "milestone: []", "milestone: ''", "depends_on: T1",
                                   "depends_on: [123]", "depends_on: null", "depends_on: ['../T1']"])
def test_invalid_optional_fields(extra: str) -> None:
    with pytest.raises(TaskSpecError, match=extra.split(":")[0]):
        parse_task_text(f"---\nid: T1\nproject: demo\ntitle: Example\n{extra}\n---")


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(TaskSpecError, match="missing.md"):
        parse_task(tmp_path / "missing.md")


def test_planning_fields() -> None:
    task = parse_task_text("---\nid: T2\nproject: demo\ntitle: Second\n"
                           "milestone: M1\ndepends_on: [T1, T-0]\nbase_branch: topic/next\n---\nBody")
    assert task.base_branch == "topic/next"
    assert task.milestone == "M1" and task.depends_on == ["T1", "T-0"]
