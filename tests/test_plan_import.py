from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
import yaml

from orch import cli
from orch.config import Config, Project
from orch.plan.gantt import gantt_rows, to_csv
from orch.plan.importer import import_csv
from orch.plan.model import Milestone, Plan, PlanError, PlanItem, dump_plan, load_plan
from orch.plan.progress import collect_progress
from orch.store import TaskStore
from orch.taskspec import parse_task, parse_task_text


@pytest.fixture
def config(tmp_path: Path) -> Config:
    project = Project("demo", tmp_path / "repo", "main", tmp_path / "wt", planning_dir=tmp_path / "planning")
    return cast(Config, SimpleNamespace(project=lambda name: project,
                                       server=SimpleNamespace(data_dir=tmp_path / "store")))


def csv_file(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "import.csv"
    path.write_text(content, encoding="utf-8-sig", newline="")
    return path


def test_dump_round_trip(tmp_path: Path) -> None:
    plan = Plan("demo", [Milestone("M", "阶段", date(2026, 11, 10))], [
        PlanItem("A", "M", date(2026, 11, 8), 2, ["B"], "Title"),
        PlanItem("B", None, None, None, [], None),
    ], None)
    output = dump_plan(plan)
    assert "阶段" in output
    data = yaml.safe_load(output)
    assert list(data) == ["project", "milestones", "tasks"]
    assert list(data["milestones"][0]) == ["id", "title", "due"]
    assert list(data["tasks"][0]) == ["id", "milestone", "start", "days", "depends_on", "title"]
    assert data["tasks"][1] == {"id": "B"}
    assert data["tasks"][0]["start"] == "2026-11-08"
    path = tmp_path / "demo.yaml"
    path.write_text(output, encoding="utf-8")
    assert replace(load_plan(path), source=None) == plan
    assert load_plan(path, text=output) == load_plan(path)


def test_new_plan_and_drafts(config: Config, tmp_path: Path) -> None:
    path = csv_file(tmp_path, 'id,title,milestone,start,end,depends_on,state\r\n'
                    'A,标题,M,2026-11-08,2026-11-09,"B; C,D E",merged\r\nB,,,,,,\r\n')
    result = import_csv(config, "demo", path)
    assert result.added == ["A", "B"] and result.updated == []
    assert result.milestones_added == ["M"]
    plan = load_plan(result.plan_path)
    assert plan.items == [PlanItem("A", "M", date(2026, 11, 8), 2, ["B", "C", "D", "E"], "标题"),
                          PlanItem("B", None, None, None, [], None)]
    assert plan.milestones == [Milestone("M", "M", None)]
    assert not result.plan_path.read_bytes().startswith(b"\xef\xbb\xbf")
    a, b = map(parse_task, result.drafts)
    assert (a.id, a.project, a.title, a.tags, a.milestone, a.depends_on) == (
        "A", "demo", "标题", [], "M", ["B", "C", "D", "E"])
    assert b.title == "B" and b.milestone is None and not b.depends_on
    assert a.body == "## 背景\n\nTODO\n\n## 要改什么\n\nTODO\n\n## 不要动什么\n\nTODO\n\n## 验收标准\n\nTODO"
    assert not config.server.data_dir.exists()


def test_updates_keep_unspecified_and_empty(config: Config, tmp_path: Path) -> None:
    path = csv_file(tmp_path, "id,title,milestone,start,end,depends_on\nA,Original,M,2026-11-08,2026-11-09,B\n")
    first = import_csv(config, "demo", path)
    spec_bytes = first.drafts[0].read_bytes()
    path = csv_file(tmp_path, "id,title\nA,New\n")
    updated = import_csv(config, "demo", path)
    assert updated.added == [] and updated.updated == ["A"] and updated.drafts == []
    expected = PlanItem("A", "M", date(2026, 11, 8), 2, ["B"], "New")
    assert load_plan(first.plan_path).items == [expected]
    path = csv_file(tmp_path, "id,title,milestone,start,end,depends_on\nA,,,,,\n")
    import_csv(config, "demo", path)
    assert load_plan(first.plan_path).items == [expected]
    assert first.drafts[0].read_bytes() == spec_bytes
    path = csv_file(tmp_path, "id,milestone,start,end\nA,N,2026-11-10,2026-11-10\n")
    result = import_csv(config, "demo", path)
    assert result.milestones_added == ["N"]
    assert load_plan(first.plan_path).items == [replace(expected, milestone="N", start=date(2026, 11, 10), days=1)]


def test_export_import_round_trip(config: Config, tmp_path: Path) -> None:
    path = csv_file(tmp_path, 'id,title,milestone,start,end,depends_on\n'
                    'A,"First, title",M,2026-11-08,2026-11-09,\nB,Next,M,2026-11-10,2026-11-10,A\n')
    result = import_csv(config, "demo", path)
    original = load_plan(result.plan_path)
    progress = collect_progress(config, "demo", today=date(2026, 11, 10))
    export = to_csv(progress, gantt_rows(progress, today=date(2026, 11, 10)), "generic")
    project = replace(config.project("demo"), planning_dir=tmp_path / "other")
    other = cast(Config, SimpleNamespace(project=lambda name: project, server=config.server))
    result = import_csv(other, "demo", csv_file(tmp_path, export))
    assert load_plan(result.plan_path).items == original.items


@pytest.mark.parametrize(("content", "message"), [
    ("title\nHello\n", "line 1.*id"),
    ("id,title\n,Empty\n", "line 2.*id"),
    ("id\n../bad\n", "line 2.*id"),
    ("id,start,end\nA,2026-11-10,2026-11-09\n", "line 2.*before start"),
    ("id,start\nA,2026-11-10\n", "line 2.*together"),
    ("id,end\nA,2026-11-10\n", "line 2.*together"),
    ("id,start,end\nA,2026-02-30,2026-03-01\n", "line 2.*ISO"),
    ("id,start,end\nA,20261110,20261111\n", "line 2.*ISO"),
    ("id,depends_on\nA,../bad\n", "line 2.*depends_on"),
    ("id,milestone\nA,../bad\n", "line 2.*milestone"),
])
def test_invalid_rows_no_writes(config: Config, tmp_path: Path, content: str, message: str) -> None:
    with pytest.raises(PlanError, match=message):
        import_csv(config, "demo", csv_file(tmp_path, content))
    assert not config.project("demo").planning_dir.exists()


def test_validation_before_writing(config: Config, tmp_path: Path) -> None:
    path = csv_file(tmp_path, "id,start,end\nA,9999-12-31,9999-12-31\n")
    with pytest.raises(PlanError, match="date range"):
        import_csv(config, "demo", path)
    assert not config.project("demo").planning_dir.exists()


def test_dry_run_and_comments(config: Config, tmp_path: Path) -> None:
    path = csv_file(tmp_path, "id,milestone\nA,M\n")
    result = import_csv(config, "demo", path, dry_run=True)
    assert result.added == ["A"] and result.milestones_added == ["M"]
    assert result.drafts == [config.project("demo").tasks_dir / "A.md"]
    assert not config.project("demo").planning_dir.exists()
    assert not config.server.data_dir.exists()
    result.plan_path.parent.mkdir(parents=True)
    original = b"# Comment\nproject: demo\n  # More\nmilestones: []\ntasks: []\n"
    result.plan_path.write_bytes(original)
    dry = import_csv(config, "demo", path, dry_run=True)
    assert "comments are not preserved" in dry.warnings[0]
    assert result.plan_path.read_bytes() == original
    assert not config.project("demo").tasks_dir.exists()
    written = import_csv(config, "demo", path)
    assert written.warnings == dry.warnings
    assert b"# Comment" not in written.plan_path.read_bytes()


def test_existing_specs_and_store_records(config: Config, tmp_path: Path) -> None:
    project = config.project("demo")
    project.tasks_dir.mkdir(parents=True)
    spec_path = project.tasks_dir / "A.md"
    spec_path.write_bytes(b"User draft, preserve exactly\r\n")
    store = TaskStore(config.server.data_dir)
    store.create(parse_task_text("---\nid: B\nproject: demo\ntitle: Stored\n---\nBody"), "test")
    before = {path: path.read_bytes() for path in config.server.data_dir.rglob("*") if path.is_file()}
    result = import_csv(config, "demo", csv_file(tmp_path, "id\nA\nB\nC\n"))
    assert result.drafts == [project.tasks_dir / "C.md"]
    assert parse_task(result.drafts[0]).id == "C"
    assert spec_path.read_bytes() == b"User draft, preserve exactly\r\n"
    assert before == {path: path.read_bytes() for path in config.server.data_dir.rglob("*") if path.is_file()}


def test_cli_import(config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                    capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "load_config", lambda path: config)
    path = csv_file(tmp_path, "id,title,milestone\nA,Title,M\n")
    command = ["--config", str(tmp_path / "orch.yaml"), "plan", "import", str(path), "--project", "demo"]
    assert cli.main([*command, "--dry-run"]) == 0
    assert "DRY RUN" in capsys.readouterr().out
    assert not config.project("demo").plan_path.exists()
    assert cli.main(command) == 0
    output = capsys.readouterr().out
    assert "Added: A" in output and "Milestones added: M" in output and "Drafts created:" in output
    assert "A.md" in output
    assert cli.main(command) == 0
    assert "Updated: A" in capsys.readouterr().out
    csv_file(tmp_path, "id,start,end\nA,2026-11-10,2026-11-09\n")
    assert cli.main(command) == 2
    assert "line 2" in capsys.readouterr().err
