from datetime import date
from pathlib import Path

import pytest
import yaml

from orch.plan.model import PlanError, load_plan


def test_plan_valid_and_missing(tmp_path: Path) -> None:
    path = tmp_path / "demo.yaml"
    empty = load_plan(path)
    assert empty.project == "demo" and empty.source is None
    assert empty.items == empty.milestones == []
    path.write_text("""project: demo
milestones:
  - {id: M1, title: First, due: 2026-11-30}
tasks:
  - {id: T1, milestone: M1, start: '2026-11-12', days: 2, title: First task}
  - {id: T2, depends_on: [T1]}
""", encoding="utf-8-sig")
    plan = load_plan(path)
    assert plan.source == path and plan.project == "demo"
    assert plan.milestones[0].due == date(2026, 11, 30)
    assert plan.items[0].start == date(2026, 11, 12) and plan.items[0].days == 2
    assert plan.items[1].depends_on == ["T1"] and plan.items[1].title is None


@pytest.mark.parametrize("data,entry", [
    ([], "plan"), ({}, "project"), ({"project": 2}, "project"),
    ({"project": "demo", "task": []}, "plan"),
    ({"project": "demo", "tasks": {}}, "tasks"),
    ({"project": "demo", "milestones": None}, "milestones"),
    ({"project": "demo", "tasks": ["T1"]}, "tasks\\[0\\]"),
    ({"project": "demo", "tasks": [{}]}, "tasks\\[0\\].id"),
    ({"project": "demo", "tasks": [{"id": "../bad"}]}, "tasks\\[0\\].id"),
    ({"project": "demo", "tasks": [{"id": "T1"}, {"id": "T1"}]}, "duplicate"),
    ({"project": "demo", "milestones": [{"id": "M1", "title": "one"}] * 2}, "duplicate"),
    ({"project": "demo", "milestones": [{"id": "M1"}]}, "title"),
    ({"project": "demo", "milestones": [{"id": "M1", "title": "one", "days": 2}]}, "unknown key"),
])
def test_plan_structure_errors(tmp_path: Path, data: object, entry: str) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(PlanError, match=entry) as error:
        load_plan(path)
    assert str(path) in str(error.value)


@pytest.mark.parametrize("fields,match", [
    ({"typo": True}, "unknown key"), ({"title": 2}, "title"),
    ({"milestone": "missing"}, "unknown milestone"), ({"milestone": []}, "milestone"),
    ({"start": "2026-11-01"}, "together"), ({"days": 2}, "together"),
    ({"start": "2026-11-01", "days": 0}, "positive"),
    ({"start": "2026-11-01", "days": -1}, "positive"),
    ({"start": "2026-11-01", "days": True}, "positive"),
    ({"start": "2026-11-01", "days": 1.5}, "positive"),
    ({"start": "2026-11-01", "days": "1"}, "positive"),
    ({"start": "2026-1-01", "days": 1}, "ISO date"),
    ({"start": "2026-02-30", "days": 1}, "ISO date"),
    ({"start": "2026-11-01T00:00:00", "days": 1}, "ISO date"),
    ({"start": 123, "days": 1}, "ISO date"),
    ({"start": "9999-12-31", "days": 1}, "date range"),
    ({"depends_on": "T0"}, "depends_on"), ({"depends_on": [123]}, "depends_on"),
    ({"depends_on": ["../T0"]}, "depends_on"),
])
def test_plan_item_errors(tmp_path: Path, fields: dict, match: str) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump({"project": "demo", "tasks": [{"id": "T1", **fields}]}), encoding="utf-8")
    with pytest.raises(PlanError, match=match) as error:
        load_plan(path)
    assert str(path) in str(error.value) and "tasks[0]" in str(error.value)


@pytest.mark.parametrize("text", ["project: [", "project: demo\nmilestones: [{id: M, title: One, due: 2026-02-30}]"])
def test_invalid_yaml(tmp_path: Path, text: str) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(PlanError, match="bad.yaml"):
        load_plan(path)
