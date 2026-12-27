from datetime import date
import pytest

from orch import cli
from orch.config import Config
from orch.plan.handoff import render_briefing, write_task_note
from orch.plan.progress import collect_progress
from orch.states import State
from test_approve import ready, invoke
from test_pipeline import pipeline_env
from test_progress import planning_config, add_record, merge


@pytest.mark.parametrize("worker,marked_from,expected", [
    ("codex", 4, "30/9"),
    ("codex", 1, "60/18"),
    ("codex", 3, "50/15"),
    ("other", 4, "60/18"),
])
def test_note_turn_usage(planning_config: Config, worker: str, marked_from: int, expected: str) -> None:
    record = add_record(planning_config, "T1", "milestone: M1")
    merge(record)
    record.update(round=3)
    for n in range(1, 4):
        marker = {"usage": "turn"} if n >= marked_from else {}
        record.events.append("agent_turn", session="demo", worker=worker,
                             tokens_in=10 * n, tokens_out=3 * n, **marker)
    path = write_task_note(planning_config, record, diffstat="")
    assert path is not None
    assert f"tokens in/out: {expected};" in path.read_text(encoding="utf-8")


def test_note_sections_and_preservation(planning_config: Config) -> None:
    config = planning_config
    record = add_record(config, "T1", "milestone: M1")
    merge(record)
    record.update(round=3, review_rounds=2, commit="abc")
    record.events.append("state", **{"from": "building", "to": "fixing"})
    record.events.append("agent_turn", tokens_in=10, tokens_out=3, model="worker")
    record.events.append("agent_turn", tokens_in=20, tokens_out=7, model="worker")
    approval = record.events.append("human", action="approve", commit="abc", merged=True)
    record.round_path(3, "final.md").write_text("x" * 4100 + "hidden tail", encoding="utf-8")
    record.round_path(2, "final.md").write_text("old report", encoding="utf-8")
    reviews = record.dir / "reviews"
    reviews.mkdir()
    for n in (10, 2, 1):
        (reviews / f"r{n}.md").write_text(f"  Comment {n}\n\nExact **Markdown**.\n", encoding="utf-8")
    (record.dir / "planner_notes.md").write_text("Use the existing API.\n\n## Rationale\nCompatibility.", encoding="utf-8-sig")
    path = write_task_note(config, record, diffstat="one.py | 2 +-\n")
    assert path == config.project("demo").notes_dir / "T1.md"
    note = path.read_text(encoding="utf-8")
    for section in ("Changes", "Review", "Worker report", "Decisions"):
        assert f"## {section}" in note
    for text in ("# T1: Spec title", "milestone: M1", "state: merged", "commit: abc",
                 "merged into base: yes", approval["ts"], "rounds: 3", "fix rounds: 1",
                 "review rounds: 2", "tokens in/out: 30/10", "default/worker", "one.py | 2 +-",
                 "Use the existing API.", "## Rationale\nCompatibility.", "Truncated"):
        assert text in note
    assert "x" * 4000 in note and "x" * 4001 not in note and "hidden tail" not in note
    assert "old report" not in note
    assert note.index("### Round 1\n") < note.index("### Round 2\n") < note.index("### Round 10\n")
    assert "  Comment 2\n\nExact **Markdown**.\n" in note
    assert record.events.read({"handoff"})[-1]["path"] == str(path)
    path.write_text("Human edits", encoding="utf-8")
    assert write_task_note(config, record, diffstat="changed") is None
    assert path.read_text(encoding="utf-8") == "Human edits"
    assert len(record.events.read({"handoff"})) == 1


def test_briefing_recent_decisions(planning_config: Config) -> None:
    config = planning_config
    for index in range(3):
        record = add_record(config, f"T{index}")
        merge(record)
        (record.dir / "planner_notes.md").write_text(f"Decision {index}", encoding="utf-8")
        write_task_note(config, record, diffstat="")
    progress = collect_progress(config, "demo", today=date(2026, 11, 9))
    for index, task in enumerate(progress.tasks):
        task.actual_end = task.actual_end.replace(day=index + 1)
    text = render_briefing(progress, config, recent=2)
    assert "Decision 0" not in text and "Decision 1" in text and "Decision 2" in text
    assert text.index("### T2") < text.index("### T1")
    assert "\x1b" not in text
    assert str(config.project("demo").plan_path) in text
    assert "Decision" not in render_briefing(progress, config, recent=0)


def test_approval_note_and_report(ready: tuple, capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    (record.dir / "planner_notes.md").write_text("Preserve compatibility.", encoding="utf-8")
    assert invoke(env, "approve", "T1", "--yes") == 0
    record = env.store.load("T1")
    note = env.config.project("demo").notes_dir / "T1.md"
    text = note.read_text(encoding="utf-8")
    assert "answer.txt" in text and "validation.txt" not in text and "output.obj" not in text
    assert "Preserve compatibility." in text and "merged into base: no" in text
    assert "## Review\n\nNone" in text
    # Approved without --merge: committed and handed off, but not in the base yet (R-06).
    assert not wt.path.exists() and record.state == State.APPROVED
    assert record.events.read({"handoff"})[-1]["path"] == str(note)
    assert invoke(env, "report", "T1") == 0
    assert f"Handoff note: {note}" in capsys.readouterr().out


def test_approval_note_failure(ready: tuple, monkeypatch: pytest.MonkeyPatch,
                               capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr(cli, "write_task_note", fail)
    assert invoke(env, "approve", "T1", "--yes") == 0
    record = env.store.load("T1")
    assert record.state == State.APPROVED and not wt.path.exists()
    assert "disk unavailable" in record.events.read({"error"})[-1]["message"]
    assert "Warning:" in capsys.readouterr().err


def test_note_default_decisions(planning_config: Config) -> None:
    record = add_record(planning_config, "T1")
    merge(record)
    path = write_task_note(planning_config, record, diffstat="")
    assert "## Decisions\n\n_Not recorded._" in path.read_text(encoding="utf-8")


def test_handoff_open_issue_preview(planning_config: Config) -> None:
    config = planning_config
    for name, day in (("A", 1), ("B", 2)):
        record = add_record(config, name, "milestone: M1")
        record.update(created=f"2026-01-0{day}T12:00:00+00:00")
        merge(record)
        record.events.append("review", verdict="pass", open_issues=[
            {"for": "Later" if n == 0 else "Submitted", "text": f"Note {name}-{n}."} for n in range(11)])
    add_record(config, "Submitted")
    text = render_briefing(collect_progress(config, "demo"), config)
    assert "Open issues: 22" in text and text.count("Note ") == 20
    assert "A#1 (M1) (goes to Later)" in text and "arrived too late for Submitted" in text
    assert "Note B-10." not in text
