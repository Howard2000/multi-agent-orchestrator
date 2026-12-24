import json
from pathlib import Path

import pytest

from orch import cli, pipeline
from orch.config import BuildSpec
from orch.states import State
from orch.store import TaskRecord
from test_pipeline import PipelineEnv, pipeline_env


def failed_task(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> TaskRecord:
    env.config.project("demo").build = BuildSpec(env.command)
    env.config.limits.token_budget_per_task = 102
    monkeypatch.setenv("FAKE_CODEX_MODE", "broken")
    record = env.run()
    assert record.state == State.FAILED
    assert record.events.tail(1)[0]["reason"] == "token_budget"
    monkeypatch.setenv("FAKE_CODEX_MODE", "fixed")
    return record


@pytest.mark.parametrize("needs_fix", [False, True])
def test_reopen_verification(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                             needs_fix: bool) -> None:
    env = pipeline_env
    record = failed_task(env, monkeypatch)
    session = record.meta["session"]
    worktree = Path(record.meta["worktree"])
    if not needs_fix:
        (worktree / "answer.txt").write_text("fixed\n", encoding="utf-8")
    pipeline.reopen_task(record, "Environment repaired")
    assert record.state == State.QUEUED
    assert record.meta["resume_mode"] == "verify" and record.meta["budget_base"] == 103
    human = record.events.read({"human"})[-1]
    assert human["action"] == "reopen" and human["by"] == "cli"
    assert human["reason"] == "Environment repaired" and human["previous_reason"] == "token_budget"
    queued = record.events.read({"state"})[-1]
    assert queued["reopened"] and queued["reason"] == "Environment repaired"
    pipeline.drive_task(env.config, record)
    assert record.state == State.AWAITING_REVIEW
    assert not record.meta.get("resume_mode")
    assert record.meta["session"] == session and Path(record.meta["worktree"]) == worktree
    events = record.events.read()
    verification = [event for event in events if event.get("round") == 2]
    assert not any(event["type"] == "agent_turn" for event in verification)
    assert any(event["type"] == "audit" for event in verification)
    assert any(event["type"] == "check" and event.get("name") == "build" for event in verification)
    assert all(event["verify_only"] for event in verification if event["type"] == "state")
    if needs_fix:
        assert record.round == 3
        call = env.history()[1]
        assert call["argv"][:2] == ["exec", "resume"] and call["argv"][-2] == session
        assert "build check failed in round 2" in call["stdin"]
        assert record.meta["tokens_billable"] == 206
        assert record.events.tail(1)[0]["over_budget"]
        assert "Billable tokens: 206 (this cycle: 103 / 102)" in pipeline.build_report(record)
    else:
        assert record.round == 2 and len(env.history()) == 1
        assert record.meta["tokens_billable"] == 103
        assert "Billable tokens: 103 (this cycle: 0 / 102)" in pipeline.build_report(record)


def test_reopen_without_session(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    monkeypatch.setenv("FAKE_CODEX_PREFLIGHT_FAIL", "1")
    record = env.run()
    assert record.state == State.FAILED and not record.meta["session"]
    assert record.events.tail(1)[0]["reason"] == "sandbox_unavailable"
    worktree = Path(record.meta["worktree"])
    partial = worktree / "partial.txt"
    partial.write_text("previous attempt", encoding="utf-8")
    pipeline.reopen_task(record, "Sandbox repaired")
    assert record.state == State.QUEUED and record.meta["resume_mode"] == "restart"
    assert record.events.read({"state"})[-1]["restart"]
    monkeypatch.delenv("FAKE_CODEX_PREFLIGHT_FAIL")
    pipeline.drive_task(env.config, record)
    assert record.state == State.AWAITING_REVIEW and record.meta["session"]
    assert record.meta["resume_mode"] is None and record.round == 2
    assert partial.read_text(encoding="utf-8") == "previous attempt"
    turn, = env.history()
    assert Path(turn["cwd"]) == worktree and turn["argv"][:2] == ["exec", "--json"]
    assert turn["stdin"].startswith(
        "The worktree may already contain partial changes from an interrupted attempt. "
        "Inspect them (git status / git diff) before continuing.\n\n"
        "You are the coding worker for this task."
    )
    assert "Task: 修复 answer" in turn["stdin"]
    states = record.events.read({"state"})
    assert [event["to"] for event in states[-4:]] == ["queued", "preparing", "coding", "awaiting_review"]
    assert all(event["restart"] for event in states[-4:])


def test_verify_only_checks_sandbox(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    record = failed_task(env, monkeypatch)
    pipeline.reopen_task(record)
    monkeypatch.setenv("FAKE_CODEX_PREFLIGHT_FAIL", "1")
    pipeline.drive_task(env.config, record)
    assert record.state == State.FAILED and len(env.history()) == 1
    assert record.events.tail(1)[0]["reason"] == "sandbox_unavailable"
    assert record.events.tail(1)[0]["verify_only"]
    preflight = record.events.read({"audit"})[-1]
    assert preflight["check"] == "sandbox_preflight" and preflight["round"] == 2 and not preflight["ok"]
    assert [event["name"] for event in record.events.read({"check"})] == ["build"]


@pytest.mark.parametrize("problem", ["abandoned", "merged", "worktree"])
def test_reopen_refused(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                        capsys: pytest.CaptureFixture[str], problem: str) -> None:
    env = pipeline_env
    record = failed_task(env, monkeypatch)
    if problem in {"abandoned", "merged"}:
        record.update(state=problem)
    else:
        record.update(worktree=str(env.root / "missing"))
    previous = record.events.read()
    assert cli.main(["--config", str(env.config.path), "reopen", record.id]) == 2
    assert problem in capsys.readouterr().err
    assert env.store.load(record.id).events.read() == previous


@pytest.mark.parametrize("waiting", [False, True])
@pytest.mark.parametrize("as_json", [False, True])
def test_cli_reopen(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                    capsys: pytest.CaptureFixture[str], waiting: bool, as_json: bool) -> None:
    env = pipeline_env
    record = failed_task(env, monkeypatch)
    monkeypatch.setattr(cli, "load_config", lambda path: env.config)
    monkeypatch.setattr(cli, "_launch_driver", lambda config, record: 12345)
    if waiting:
        monkeypatch.setattr(cli, "schedule", lambda *args, **kwargs: [])
    capsys.readouterr()
    args = ["--config", str(env.config.path), "reopen", record.id, "--reason", "Flaky environment"]
    assert cli.main(args + (["--json"] if as_json else [])) == 0
    output = capsys.readouterr().out
    if as_json:
        result = json.loads(output)
        assert result["id"] == record.id and result["state"] == "queued"
        assert result.get("waiting", False) == waiting
        assert result["pid"] == (None if waiting else 12345)
    else:
        assert "waiting for a worker slot" in output if waiting else "pid 12345" in output
    assert env.store.load(record.id).meta["resume_mode"] == "verify"
