from datetime import date, datetime
import json
from pathlib import Path

import pytest
import yaml

from orch import cli
from orch.config import Config, load_config
from orch.plan.model import PlanError
from orch.plan.progress import collect_progress
from orch.states import State
from orch.store import TaskRecord, TaskStore
from orch.taskspec import parse_task_text


@pytest.fixture
def planning_config(tmp_path: Path) -> Config:
    path = tmp_path / "orch.yaml"
    path.write_text(yaml.safe_dump({
        "version": 1, "codex": {"wrapper": "fake.cmd"},
        "server": {"data_dir": "data"},
        "profiles": {"default": {"model": "fake", "effort": "low"}},
        "projects": {"demo": {"repo": "repo", "base_branch": "main", "worktree_root": "wt",
                               "planning_dir": "planning"}},
    }), encoding="utf-8")
    return load_config(path)


def task_text(task_id: str, extra: str = "", title: str = "Spec title") -> str:
    return f"---\nid: {task_id}\nproject: demo\ntitle: {title}\n{extra}\n---\nBody\n"


def add_record(config: Config, task_id: str, extra: str = "") -> TaskRecord:
    return TaskStore(config.server.data_dir).create(parse_task_text(task_text(task_id, extra)), "default")


def merge(record: TaskRecord) -> None:
    for state in (State.QUEUED, State.PREPARING, State.CODING, State.AWAITING_REVIEW,
                  State.REVIEW_PASSED, State.AWAITING_HUMAN, State.MERGED):
        record.transition(state)


def write_plan(config: Config, tasks: list[dict], milestones: list[dict] | None = None) -> None:
    path = config.project("demo").plan_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"project": "demo", "tasks": tasks,
                                    "milestones": milestones or []}), encoding="utf-8")


def test_union_events_flags_and_read_only(planning_config: Config) -> None:
    config = planning_config
    project = config.project("demo")
    assert project.planning_dir == config.path.parent / "planning"
    project.tasks_dir.mkdir(parents=True)
    (project.tasks_dir / "S.md").write_text(task_text("S", "depends_on: [M]"), encoding="utf-8-sig")
    (project.tasks_dir / "bad.md").write_text("not a spec", encoding="utf-8")
    (project.tasks_dir / "bad-date.md").write_text(task_text("bad-date", "due: 2026-02-30"), encoding="utf-8")
    merged = add_record(config, "M", "milestone: MS\ndepends_on: [D]")
    assert merged.spec().milestone == "MS" and merged.spec().depends_on == ["D"]
    merge(merged)
    retry = add_record(config, "R")
    for state in (State.QUEUED, State.PREPARING, State.FAILED, State.QUEUED):
        retry.transition(state)
    failed = add_record(config, "F")
    failed.transition(State.QUEUED)
    failed.transition(State.FAILED)
    other = add_record(config, "other")
    other.update(project="elsewhere")
    with retry.events.path.open("a", encoding="utf-8") as stream:
        stream.write('invalid\n[]\n{"type":"state","ts":"not a date"}\n'
                     '{"type":"state","ts":"2026-11-01T00:00:00","to":[]}\n')
    write_plan(config, [
        {"id": "P", "start": "2026-11-01", "days": 2, "depends_on": ["missing"], "title": "Plan title"},
        {"id": "S", "start": "2026-11-02", "days": 1},
        {"id": "M", "start": "2026-11-01", "days": 1},
        {"id": "X"},
    ])
    before = {p: p.read_bytes() for p in config.path.parent.rglob("*") if p.is_file()}
    progress = collect_progress(config, "demo", today=date(2026, 11, 3))
    tasks = {t.id: t for t in progress.tasks}
    assert set(tasks) == {"P", "S", "M", "R", "F", "X"}
    assert tasks["P"].state == "planned" and not tasks["P"].has_spec
    assert tasks["P"].title == "Plan title" and tasks["X"].title == "X"
    assert tasks["M"].title == "Spec title"
    assert tasks["S"].ready and tasks["S"].has_spec and tasks["S"].late
    assert tasks["S"].planned_end == date(2026, 11, 3)
    assert tasks["P"].blocked_by == ["missing"] and not tasks["P"].ready
    assert tasks["X"].ready and not tasks["X"].late
    assert not tasks["M"].late and tasks["M"].state == "merged"
    assert tasks["R"].state == "queued" and tasks["R"].actual_end is None
    states = retry.events.read({"state"})
    assert tasks["R"].actual_start == datetime.fromisoformat(states[2]["ts"])
    assert tasks["F"].actual_end == datetime.fromisoformat(failed.events.read({"state"})[-1]["ts"])
    assert tasks["M"].actual_end == datetime.fromisoformat(merged.events.read({"state"})[-1]["ts"])
    assert any("bad.md" in w for w in progress.warnings)
    assert any("bad-date.md" in w for w in progress.warnings)
    assert any("unknown dependency missing" in w for w in progress.warnings)
    assert before == {p: p.read_bytes() for p in config.path.parent.rglob("*") if p.is_file()}


def test_open_issue_unknown_target(planning_config: Config) -> None:
    config = planning_config
    write_plan(config, [{"id": "Planned"}])
    directory = config.project("demo").tasks_dir
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "Spec.md").write_text(task_text("Spec"), encoding="utf-8")
    pending = add_record(config, "Recorded")
    pending.events.append("review", verdict="pass", open_issues=[{"for": "Later", "text": "Pending"}])
    record = add_record(config, "A")
    record.events.append("review", verdict="pass", open_issues=[{"for": "Obsolete", "text": "Old"}])
    record.events.append("review", verdict="pass", open_issues=[
        {"for": target, "text": "Check parser."} for target in (None, "Planned", "Spec", "Recorded", "Missing")])
    merge(record)
    assert collect_progress(config, "demo").warnings == ["A: open issue refers to unknown task Missing"]


def test_conflicts_cycles_and_order(planning_config: Config) -> None:
    config = planning_config
    project = config.project("demo")
    project.tasks_dir.mkdir(parents=True)
    (project.tasks_dir / "B.md").write_text(task_text("B", "milestone: M2\ndepends_on: [C]"), encoding="utf-8")
    (project.tasks_dir / "D.md").write_text(task_text("D"), encoding="utf-8")
    write_plan(config, [
        {"id": "A", "milestone": "M1", "start": "2026-11-02", "days": 1},
        {"id": "Z", "milestone": "M1", "start": "2026-11-01", "days": 1},
        {"id": "B", "milestone": "M1", "depends_on": ["A"], "title": "Plan title"},
        {"id": "C", "milestone": "M2", "depends_on": ["B"]},
        {"id": "D", "milestone": "M1", "depends_on": ["A"]},
        {"id": "E"},
    ], [{"id": "M1", "title": "One"}, {"id": "M2", "title": "Two"}])
    progress = collect_progress(config, "demo")
    assert [t.id for t in progress.tasks] == ["Z", "A", "B", "D", "C", "E"]
    assert sum("B: milestone" in w for w in progress.warnings) == 1
    assert sum("B: depends_on" in w for w in progress.warnings) == 1
    assert any("B -> C -> B" in w for w in progress.warnings)
    assert progress.tasks[2].title == "Spec title"
    assert progress.tasks[2].milestone == "M1"
    assert progress.tasks[3].ready  # A spec's empty dependencies override the plan too.


def test_project_mismatch(planning_config: Config) -> None:
    path = planning_config.project("demo").plan_path
    path.parent.mkdir(parents=True)
    path.write_text("project: other", encoding="utf-8")
    with pytest.raises(PlanError, match="project"):
        collect_progress(planning_config, "demo")


def test_progress_and_handoff_cli(planning_config: Config, capsys: pytest.CaptureFixture[str]) -> None:
    config = planning_config
    write_plan(config, [{"id": "T1", "start": "2020-01-01", "days": 1},
                        {"id": "T2", "depends_on": ["T1"]}])
    base = ["--config", str(config.path)]
    assert cli.main(base + ["progress", "demo"]) == 0
    output = capsys.readouterr().out
    assert "ID\tMILESTONE\tSTATE\tPLANNED\tACTUAL\tFLAGS" in output
    assert "Next: T1" in output and "blocked:T1" in output and "late" in output
    assert cli.main(base + ["progress", "demo", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["tasks"][0]["planned_end"] == "2020-01-02"
    assert cli.main(base + ["handoff", "demo"]) == 0
    output = capsys.readouterr().out
    for text in ("T1", "T2", "## Ready next", "## Blocked", "## Late", "## Milestones"):
        assert text in output
    destination = config.path.parent / "briefing.md"
    assert cli.main(base + ["handoff", "demo", "-o", str(destination)]) == 0
    assert destination.read_text(encoding="utf-8") == output
    for command in ("progress", "handoff"):
        assert cli.main(base + [command, "missing"]) == 2
    config.project("demo").plan_path.write_text("project: elsewhere", encoding="utf-8")
    assert cli.main(base + ["progress", "demo"]) == 2


def test_setup_uses_planning_dir(planning_config: Config, capsys: pytest.CaptureFixture[str]) -> None:
    config = planning_config
    assert cli.main(["--config", str(config.path), "setup-claude", str(config.path.parent),
                     "--project", "demo", "--dry-run"]) == 0
    assert str(config.project("demo").tasks_dir) in capsys.readouterr().out


def test_milestone_from_submitted_description_only_without_item(planning_config: Config) -> None:
    add_record(planning_config, "A", "milestone: M1")
    add_record(planning_config, "B", "milestone: M1")
    write_plan(planning_config, [{"id": "B"}])
    progress = collect_progress(planning_config, "demo")
    assert {t.id: t.milestone for t in progress.tasks} == {"A": "M1", "B": None}


@pytest.mark.parametrize("description", [None, b"Invalid description", b"\xff"], ids=["missing", "malformed", "encoding"])
def test_progress_without_saved_description(planning_config: Config, description: bytes | None) -> None:
    config = planning_config
    for name in ("A", "B"):
        record = add_record(config, name)
        merge(record)
        path = record.dir / "task.md"
        if description is None:
            path.unlink()
        else:
            path.write_bytes(description)
    directory = config.project("demo").tasks_dir
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "B.md").write_text(task_text("B", "milestone: M1"), encoding="utf-8")

    progress = collect_progress(config, "demo")
    assert {t.id: (t.state, t.milestone) for t in progress.tasks} == {
        "A": ("merged", None), "B": ("merged", "M1")}
    if description is None:
        assert not progress.warnings
    else:
        assert len(progress.warnings) == 2
        assert all("task.md" in warning for warning in progress.warnings)
