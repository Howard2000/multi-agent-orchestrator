import csv
from dataclasses import replace
from datetime import date, datetime, timedelta
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orch import cli
from orch.config import Project
from orch.plan.gantt import gantt_rows, to_csv, to_json, to_mermaid
from orch.plan.model import Milestone, PlanError
from orch.plan.progress import ProjectProgress, TaskProgress


TODAY = date(2026, 11, 10)


@pytest.fixture
def progress() -> ProjectProgress:
    def task(task_id: str, title: str, milestone: str | None, state: str,
             start: date | None = None, days: int = 2, actual: bool = False,
             ended: bool = False, late: bool = False) -> TaskProgress:
        return TaskProgress(task_id, title, milestone, [], state, True, start,
                            start + timedelta(days=days) if start else None,
                            datetime(2026, 11, 8, 12) if actual else None,
                            datetime(2026, 11, 9, 23) if ended else None,
                            [], state == "planned", late)

    return ProjectProgress("demo", [Milestone("M1", "First: # stage", TODAY),
                                    Milestone("M2", "Second", None)], [
        task("A.B", "Ship: #one;\nnow", "M1", "merged", date(2026, 11, 8), actual=True, ended=True),
        task("A-B", "Working", "M1", "coding", date(2026, 11, 8), actual=True, late=True),
        task("A_B_2", "Next", "M2", "planned", TODAY, days=1),
        task("U", "No dates", None, "planned"),
    ], [])


def test_rows_inclusive_actual_and_unstarted(progress: ProjectProgress) -> None:
    rows = gantt_rows(progress, today=TODAY)
    assert rows[0].planned_end == date(2026, 11, 9)
    assert rows[0].actual_start == date(2026, 11, 8)
    assert rows[0].actual_end == date(2026, 11, 9)
    assert rows[1].actual_end == TODAY
    assert rows[2].planned_start == rows[2].planned_end == TODAY
    assert rows[2].actual_start is rows[2].actual_end is None
    assert rows[3].planned_start is rows[3].planned_end is None
    progress.tasks[1].state = "failed"
    assert gantt_rows(progress, today=TODAY)[1].actual_end is None


def test_mermaid_golden(progress: ProjectProgress) -> None:
    assert to_mermaid(progress, gantt_rows(progress, today=TODAY)) == """gantt
    title demo
    dateFormat YYYY-MM-DD
    axisFormat %m-%d
    section First stage
    First stage due :milestone, m_M1, 2026-11-10, 0d
    A.B Ship one now :done, p_A_B, 2026-11-08, 2d
    A.B actual :done, a_A_B, 2026-11-08, 2d
    A-B Working :active, crit, p_A_B_2, 2026-11-08, 2d
    A-B actual :active, crit, a_A_B_2, 2026-11-08, 3d
    section Second
    A_B_2 Next :p_A_B_2_2, 2026-11-10, 1d
    section Unassigned
    %% unscheduled: U
"""


def test_mermaid_titles_and_unknown_milestone(progress: ProjectProgress) -> None:
    progress.project = "Project: #;\n title"
    progress.tasks[2].title = "x" * 80
    progress.tasks[2].milestone = "unknown"
    rendered = to_mermaid(progress, gantt_rows(progress, today=TODAY))
    assert "title Project title" in rendered
    assert "x" * 60 + " :p_" in rendered
    assert "x" * 61 not in rendered
    assert rendered.index("section Unassigned") < rendered.index("A_B_2 ")


def test_csv_generic(progress: ProjectProgress) -> None:
    rows = gantt_rows(progress, today=TODAY)
    rows[1].depends_on = ["A.B", "missing"]
    rows[1].blocked_by = ["missing"]
    output = to_csv(progress, rows, "generic")
    assert output.startswith("id,title,milestone,start,end,depends_on,state,actual_start,actual_end,flags\r\n")
    assert "\r\r\n" not in output
    parsed = list(csv.DictReader(io.StringIO(output, newline="")))
    assert parsed[0]["title"] == "Ship: #one;\nnow"
    assert parsed[0]["end"] == "2026-11-09"
    assert parsed[1]["depends_on"] == "A.B;missing"
    assert parsed[1]["flags"] == "blocked:missing late"
    assert parsed[2]["flags"] == "ready"
    assert parsed[3]["milestone"] == parsed[3]["start"] == parsed[3]["actual_end"] == ""
    with pytest.raises(PlanError, match="dialect"):
        to_csv(progress, rows, "bad")


def test_csv_jira(progress: ProjectProgress) -> None:
    rows = gantt_rows(progress, today=TODAY)
    rows[1].depends_on = ["A.B", "missing", "A_B_2"]
    rows.extend([replace(rows[3], id="F", state="failed"),
                 replace(rows[3], id="X", state="abandoned")])
    data = list(csv.reader(io.StringIO(to_csv(progress, rows, "jira"))))
    assert data[0] == ["Issue Id", "Summary", "Issue Type", "Status", "Start date", "Due date",
                       "Parent Id", "Labels", "Description"] + ["Inward issue link (Blocks)"] * 3
    assert data[1][:3] == ["1", "First: # stage", "Epic"]
    assert data[1][5] == "2026-11-10"
    assert data[2][:3] == ["2", "Second", "Epic"]
    assert [row[0] for row in data[3:]] == ["3", "4", "5", "6", "7", "8"]
    assert [row[6] for row in data[3:]] == ["1", "1", "2", "", "", ""]
    assert [row[3] for row in data[3:]] == ["Done", "In Progress", "To Do", "To Do", "Done", "Done"]
    assert data[3][4:6] == ["2026-11-08", "2026-11-09"]
    assert data[4][9:] == ["3", "5", ""]
    assert data[7][7:9] == ["orch F orch-failed", "orch task F"]
    assert data[8][7] == "orch X orch-abandoned"
    assert all(len(row) == 12 for row in data)
    assert len(next(csv.reader(io.StringIO(to_csv(progress, [], "jira"))))) == 9


def test_json(progress: ProjectProgress) -> None:
    data = json.loads(to_json(progress, gantt_rows(progress, today=TODAY)))
    assert list(data) == ["project", "milestones", "rows"]
    assert data["milestones"][0] == {"id": "M1", "title": "First: # stage", "due": "2026-11-10"}
    assert data["rows"][0]["planned_end"] == "2026-11-09"
    assert data["rows"][1]["actual_end"] == "2026-11-10"
    assert data["rows"][3]["actual_start"] is None


def test_cli_write_and_exports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                               capsys: pytest.CaptureFixture[str], progress: ProjectProgress) -> None:
    project = Project("demo", tmp_path, "main", tmp_path / "wt", planning_dir=tmp_path)
    config = SimpleNamespace(project=lambda name: project)
    monkeypatch.setattr(cli, "load_config", lambda path: config)
    monkeypatch.setattr(cli, "collect_progress", lambda config, name: progress)
    command = ["--config", str(tmp_path / "orch.yaml"), "gantt", "demo", "--format", "mermaid", "--write"]
    assert cli.main(command) == 0
    path = project.plan_path.with_suffix(".md")
    assert str(path) in capsys.readouterr().out
    assert path.read_text(encoding="utf-8").startswith("# demo plan\n")
    original = path.read_bytes()
    path.write_bytes(b"Before\r\n" + original + b"After\r\n")
    progress.tasks[0].title = "Changed"
    assert cli.main(command) == 0
    result = path.read_bytes()
    assert result.startswith(b"Before\r\n# demo plan\n")
    assert result.endswith(b"After\r\n")
    assert result.count(b"```mermaid") == 1
    assert b"Changed" in result and b"Ship one now" not in result
    path.write_text("Existing notes", encoding="utf-8")
    assert cli.main(command) == 0
    assert path.read_text(encoding="utf-8").startswith("Existing notes\n\n<!-- orch:gantt:begin -->")
    export = tmp_path / "export.csv"
    assert cli.main([*command[:2], "gantt", "demo", "--format", "csv", "--dialect", "jira", "-o", str(export)]) == 0
    assert export.read_bytes().startswith(b"\xef\xbb\xbfIssue Id,")
    assert b"\r\r\n" not in export.read_bytes()
    assert "yyyy-MM-dd" in capsys.readouterr().err
    assert cli.main([*command[:2], "gantt", "demo", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["project"] == "demo"


@pytest.mark.parametrize("args", [
    ["--format", "mermaid", "--dialect", "generic"],
    ["--format", "json", "--dialect", "jira"],
    ["--format", "csv", "--write"],
])
def test_cli_bad_combinations(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["gantt", "demo", *args]) == 2
    assert "only supported" in capsys.readouterr().err
