import json
import os
import subprocess
import sys
import time

import pytest

from orch import cli, ops, planner
from orch.open_issues import CarriedIssue
from orch.config import Config
from orch.store import TaskRecord
from orch.pipeline import build_report, drive_task, start_task
from orch.states import State
from orch.store import StoreError
from orch.taskspec import parse_task
from test_cli import invoke
from test_pipeline import PipelineEnv, pipeline_env


def test_start_and_driver_ownership(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    record = start_task(env.config, env.spec, env.store)
    assert record.state == State.QUEUED and record.meta["worktree"] is None
    record.update(pid=os.getppid())
    with pytest.raises(StoreError, match="still alive"):
        drive_task(env.config, record)
    assert env.store.load(record.id).meta == record.meta
    record.update(pid=None)
    drive_task(env.config, record)
    with pytest.raises(StoreError, match="awaiting_review"):
        drive_task(env.config, record)


def test_review_rework_and_pass(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.run()
    original = dict(record.meta)
    comments = env.root / "comments.md"
    comments.write_text("\ufeffPlease explain the edge case.", encoding="utf-8")

    def launch(config: Config, record: TaskRecord) -> int:
        drive_task(config, record)
        return os.getpid()

    monkeypatch.setattr(cli, "_launch_driver", launch)
    assert invoke(env, "review", "T1", "--request-changes", str(comments), "--json") == 0
    assert json.loads(capsys.readouterr().out)["id"] == "T1"
    record = env.store.load("T1")
    assert record.state == State.AWAITING_REVIEW and record.round == 2
    assert record.meta["session"] == original["session"]
    assert record.meta["tokens_billable"] == original["tokens_billable"] * 2
    assert record.meta["worktree"] == original["worktree"]
    assert record.meta["review_rounds"] == 1
    assert "Please explain" in env.history()[1]["stdin"]
    assert env.history()[1]["argv"][:2] == ["exec", "resume"]
    assert env.history()[1]["argv"][-2] == original["session"]
    review = record.events.read({"review"})[0]
    assert review["by"] == "claude" and review["verdict"] == "changes_requested"
    assert review["comments_chars"] == len("Please explain the edge case.")
    assert "categories" not in review and "lesson" not in review
    assert (record.dir / "reviews/r1.md").read_text(encoding="utf-8") == "Please explain the edge case."
    assert "Review rounds: 1" in build_report(record)
    assert "comments=" + review["comments_path"] in build_report(record)
    assert invoke(env, "review", "T1", "--pass", "--by", "reviewer", "--json") == 0
    assert json.loads(capsys.readouterr().out)["state"] == "awaiting_human"
    record = env.store.load("T1")
    assert record.events.read({"review"})[-1]["by"] == "reviewer"
    assert "Review: pass" in (record.dir / "report.md").read_text(encoding="utf-8")
    assert invoke(env, "review", "T1", "--pass") == 2
    assert "awaiting_human" in capsys.readouterr().err


def test_review_operation_checks_and_records_text(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    record = env.run()
    before = dict(record.meta)
    with pytest.raises(StoreError, match="review comments must be non-empty"):
        ops.review(env.config, env.store, record.id, verdict="changes_requested", comments=" ", by="api")
    assert env.store.load(record.id).meta == before
    assert not record.events.read({"review"})
    result = ops.review(env.config, env.store, record.id, verdict="changes_requested",
                        comments="Correct the edge case.", notes="The implementation needs one revision.",
                        by="api")
    assert result.state == State.CHANGES_REQUESTED
    updated = env.store.load(record.id)
    assert updated.meta["review_rounds"] == 1
    assert (record.dir / "reviews/r1.md").read_text(encoding="utf-8") == "Correct the edge case."
    assert updated.events.read({"review"})[-1]["by"] == "api"


def test_open_issues_require_pass(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state=State.AWAITING_REVIEW.value)
    with pytest.raises(StoreError, match="open_issues"):
        ops.review(env.config, env.store, record.id, verdict="changes_requested", by="api",
                   comments="Fix it.", open_issues=[{"text": "later"}])
    with pytest.raises(StoreError, match="open_issues"):
        ops.review(env.config, env.store, record.id, verdict="pass", by="api", open_issues=[{"text": "  "}])
    assert not record.events.read({"review"})
    ops.review(env.config, env.store, record.id, verdict="pass", by="api", open_issues=[{"text": " later "}])
    event, = record.events.read({"review"})
    assert event["open_issues"] == [{"for": None, "text": "later"}]


@pytest.mark.parametrize(("name", "content"), [
    ("issues.yaml", "- for: T2\n  text: Check parser.\n"),
    ("issues.json", '[{"for":"T2","text":" Check parser. "}]'),
])
def test_review_cli_open_issues(pipeline_env: PipelineEnv, name: str, content: str) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state=State.AWAITING_REVIEW.value)
    path = env.root / name
    path.write_text(content, encoding="utf-8-sig")
    assert invoke(env, "review", record.id, "--pass", "--open-issues", str(path)) == 0
    event, = record.events.read({"review"})
    assert event["open_issues"] == [{"for": "T2", "text": "Check parser."}]


def test_review_cli_open_issue_errors(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state=State.AWAITING_REVIEW.value)
    path = env.root / "issues.yaml"
    for content in (None, "", "invalid: [", "- text: null", "null", "- for: ../bad\n  text: Note"):
        if content is not None:
            path.write_text(content, encoding="utf-8")
        assert invoke(env, "review", record.id, "--pass", "--open-issues", str(path)) == 2
        assert str(path) in capsys.readouterr().err
    assert not record.events.read({"review"})
    assert invoke(env, "review", record.id, "--pass") == 0
    assert "open_issues" not in record.events.read({"review"})[-1]


def test_review_records_classification(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state=State.AWAITING_REVIEW.value)
    ops.review(env.config, env.store, record.id, verdict="changes_requested", by="claude",
               comments="Correct the edge case.", categories=[" Tests ", "scope", "TESTS"],
               lesson=" Cover\n the edge case. ")
    event, = record.events.read({"review"})
    assert event["categories"] == ["tests", "scope"]
    assert event["lesson"] == "Cover the edge case."


@pytest.mark.parametrize(("verdict", "categories", "lesson", "error"), [
    ("pass", [], None, "require changes_requested"),
    ("pass", None, "", "require changes_requested"),
    ("changes_requested", ["unknown"], None, "unknown rejection category"),
    ("changes_requested", ["tests"], "x" * 301, "lesson must be at most 300"),
])
def test_invalid_review_classification_does_not_write(
    pipeline_env: PipelineEnv, verdict: str, categories: list[str] | None, lesson: str | None, error: str,
) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state=State.AWAITING_REVIEW.value)
    before = dict(record.meta)
    events = record.events.read()
    with pytest.raises(StoreError, match=error):
        ops.review(env.config, env.store, record.id, verdict=verdict, by="claude", comments="Fix it.",
                   notes="A decision.", categories=categories, lesson=lesson)
    assert env.store.load(record.id).meta == before
    assert record.events.read() == events
    assert not (record.dir / "reviews").exists()
    assert not (record.dir / "planner_notes.md").exists()


def test_review_limit_and_empty(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str],
                                monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    record = env.run()
    comments = env.root / "comments.md"
    comments.write_text(" \n", encoding="utf-8")
    assert invoke(env, "review", "T1", "--request-changes", str(comments)) == 2
    assert "non-empty" in capsys.readouterr().err
    record.update(review_rounds=env.config.limits.max_review_rounds)
    before = dict(record.meta)
    events = record.events.read()
    review = planner.PlannerReview("changes_requested", "Fix it", "", planner.PlannerUsage())
    with pytest.raises(StoreError, match="max_review_rounds"):
        planner.apply_review(env.config, env.store, record.id, review)
    assert env.store.load("T1").meta == before and record.events.read() == events
    assert not (record.dir / "reviews").exists()

    monkeypatch.setattr(cli, "_launch_driver", lambda config, task: os.getpid())
    comments.write_text("Fix it", encoding="utf-8")
    assert invoke(env, "review", "T1", "--request-changes", str(comments)) == 0
    assert env.store.load("T1").meta["review_rounds"] == 4
    assert (record.dir / "reviews/r4.md").read_text(encoding="utf-8") == "Fix it"


@pytest.mark.parametrize("state,pid,expected", [(State.FAILED, None, 3),
                                               (State.REVIEW_PASSED, 999999999, 4),
                                               (State.QUEUED, os.getpid(), 5)],
                         ids=["failed", "dead", "running"])
def test_wait_exits(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str],
                    monkeypatch: pytest.MonkeyPatch,
                    state: State, pid: int | None, expected: int) -> None:
    env = pipeline_env
    record = start_task(env.config, env.spec, env.store)
    if state == State.FAILED:
        record.transition(state, reason="simulated failure")
    elif state == State.QUEUED:
        monkeypatch.setattr(cli, "schedule", lambda *args, **kwargs: [])
    elif state == State.REVIEW_PASSED:
        record.update(state=state.value)
    record.update(pid=pid)
    assert invoke(env, "wait", "T1", "--timeout", "0", "--json") == expected
    result = json.loads(capsys.readouterr().out)
    assert result["exit"] == expected and result["state"] == state.value
    if expected == 3:
        assert result["reason"] == "simulated failure"
        assert invoke(env, "wait", "T1", "--until", "failed,awaiting_review") == 0


def test_detached_submit_wait(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    submitted = subprocess.run([sys.executable, "-m", "orch.cli", "--config", str(env.config.path),
                                "submit", str(env.spec), "--json"],
                               capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert submitted.returncode == 0, submitted.stderr
    result = json.loads(submitted.stdout)
    assert result["id"] == "T1" and result["pid"] > 0
    assert invoke(env, "wait", "T1", "--interval", "0.05", "--timeout", "30", "--json") == 0
    assert json.loads(capsys.readouterr().out)["state"] == "awaiting_review"
    # Wait for report generation and PID cleanup before the fixture directory is reused.
    deadline = time.monotonic() + 10
    while env.store.load("T1").meta.get("pid") and time.monotonic() < deadline:
        time.sleep(0.05)
    assert env.store.load("T1").meta["pid"] is None


def test_wait_retries_transient_meta(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                    capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = start_task(env.config, env.spec, env.store)
    record.transition(State.FAILED, reason="test")
    original = cli.TaskStore.load
    calls = 0

    def load(store: cli.TaskStore, task_id: str) -> TaskRecord:
        nonlocal calls
        calls += 1
        if calls < 3:
            try:
                raise json.JSONDecodeError("transient", "", 0)
            except ValueError as exc:
                raise StoreError("meta.json: transient") from exc
        return original(store, task_id)

    monkeypatch.setattr(cli.TaskStore, "load", load)
    assert invoke(env, "wait", "T1", "--json") == 3
    assert calls == 3 and json.loads(capsys.readouterr().out)["reason"] == "test"


def test_review_cycle_resets_fix_limit(pipeline_env: PipelineEnv,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    from orch.config import BuildSpec
    from test_pipeline import sequence

    env = pipeline_env
    env.config.project("demo").build = BuildSpec(env.command)
    env.config.limits.max_fix_rounds = 1
    sequence(env, monkeypatch, "broken,fixed,broken,fixed")
    record = env.run()
    assert record.round == 2 and record.state == State.AWAITING_REVIEW
    comments = record.dir / "review.md"
    comments.write_text("Handle the edge case", encoding="utf-8")
    record.update(review_comments_path=str(comments))
    record.transition(State.CHANGES_REQUESTED)
    drive_task(env.config, record)
    assert record.round == 4 and record.state == State.AWAITING_REVIEW
    assert len({event["session"] for event in record.events.read({"agent_turn"})}) == 1


def test_review_notes(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                      capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.run()
    notes = env.root / "notes.md"
    notes.write_text("\ufeff \n", encoding="utf-8")
    assert invoke(env, "review", "T1", "--pass", "--notes", str(notes)) == 2
    assert env.store.load("T1").state == State.AWAITING_REVIEW
    assert not (record.dir / "planner_notes.md").exists()
    assert "non-empty" in capsys.readouterr().err
    notes.write_text("\ufeffFirst decision.", encoding="utf-8")
    comments = env.root / "comments.md"
    comments.write_text("Fix it", encoding="utf-8")
    monkeypatch.setattr(cli, "_launch_driver", lambda config, record: 123)
    assert invoke(env, "review", "T1", "--request-changes", str(comments), "--notes", str(notes)) == 0
    assert (record.dir / "planner_notes.md").read_text(encoding="utf-8") == "First decision."
    assert record.events.read({"review"})[-1]["notes_chars"] == len("First decision.")
    record = env.store.load("T1")
    record.transition(State.CODING)
    record.transition(State.AWAITING_REVIEW)
    notes.write_text("Latest decision.", encoding="utf-8")
    assert invoke(env, "review", "T1", "--pass", "--notes", str(notes)) == 0
    assert (record.dir / "planner_notes.md").read_text(encoding="utf-8") == "Latest decision."
    assert record.events.read({"review"})[-1]["notes_chars"] == len("Latest decision.")


def test_replay_request_after_review_event(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    record = env.run()

    def interrupted(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(TaskRecord, "transition", interrupted)
        ops.review(env.config, env.store, record.id, verdict="changes_requested", by="api", comments="Fix demo")
    saved = env.store.load(record.id)
    assert saved.state == State.AWAITING_REVIEW and saved.meta["review_rounds"] == 0
    assert len(saved.events.read({"review"})) == 1
    ops.review(env.config, env.store, record.id, verdict="changes_requested", by="api", comments="Fix demo")
    assert len(saved.events.read({"review"})) == 1
    assert env.store.load(record.id).meta["review_rounds"] == 1


def test_review_cli_carried(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state=State.AWAITING_REVIEW.value)
    note = CarriedIssue("A", record.id, "Check parser.", "A#2")
    record.events.append("pack", role="worker", carried=[note.as_event()])
    path = env.root / "answers.yaml"
    answer = dict(id="A#2", status="resolved", reason="Covered by tests")
    for invalid in (None, {}, [None], [dict(answer, id="A#1")], [dict(answer, reason=" ")],
                    [dict(answer, status="done")], [dict(answer, hash="fake")],
                    [answer, dict(answer, status="open")]):
        path.write_text(json.dumps(invalid), encoding="utf-8")
        assert invoke(env, "review", record.id, "--pass", "--carried", str(path)) == 2
        assert str(path) in capsys.readouterr().err
    path.write_text('- id: "A#2"\n  status: resolved\n  reason: Covered by tests\n', encoding="utf-8-sig")
    assert invoke(env, "review", record.id, "--request-changes", str(path), "--carried", str(path)) == 2
    assert not record.events.read({"review"})
    assert invoke(env, "review", record.id, "--pass", "--carried", str(path)) == 0
    event, = record.events.read({"review"})
    assert event["carried"] == [dict(answer, hash=note.hash)]
