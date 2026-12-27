from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from orch import cli, ops, pipeline, prepare, proc
from orch.config import BuildSpec
from orch.states import State
from orch.store import StoreError, TaskRecord
from orch.worktree import git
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


@pytest.mark.parametrize("created", [4.5, None])
def test_reopen_after_process_left(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                   created: float | None) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    record = pipeline.start_task(env.config, env.spec, env.store)
    record.transition(State.PREPARING)
    wt = pipeline.create_worktree(project.repo, project.worktree_root, record.id, project.base_branch)
    children = [{"role": "prepare", "pid": 123, "created": created}]
    record.update(repo=str(wt.repo), worktree=str(wt.path), branch=wt.branch, base_commit=wt.base_commit,
                  children=children)
    pending = prepare.interruption_path(wt.path)
    pending.write_text(json.dumps({"head": wt.base_commit, "files": {}}), encoding="utf-8")
    (wt.path / "demo.txt").write_bytes(b"unfinished")
    record.transition(State.FAILED, reason="process_left")
    stop = Mock(side_effect=proc.ProcError("Still running after cleanup: 123, 789"))
    monkeypatch.setattr(proc, "stop_tree", stop)
    with pytest.raises(StoreError):
        pipeline.reopen_task(record, by="auto")
    if created is not None:
        with pytest.raises(StoreError, match="123.*789"):
            pipeline.reopen_task(record)
        stop.assert_called_once_with(123, created=created)
        assert record.state == State.FAILED and record.meta["children"] == children
        stop.reset_mock()
        stop.side_effect = None

    pipeline.reopen_task(record, by="api")
    if created is None:
        stop.assert_not_called()
    else:
        stop.assert_called_once_with(123, created=created)
    assert record.state == State.QUEUED and env.store.load(record.id).meta["children"] == []
    assert pending.is_file()
    pipeline.drive_task(env.config, record)
    assert record.state == State.FAILED and pending.is_file()
    assert record.events.read({"state"})[-1]["reason"] == "prepare_interrupted"
    assert record.events.read({"error"})[-1]["paths"] == ["demo.txt"]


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
    assert "undone_commit" not in human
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


@pytest.fixture
def failed_approval(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> TaskRecord:
    record = failed_task(pipeline_env, monkeypatch)
    path = Path(record.meta["worktree"])
    (path / "demo.txt").write_bytes(b"demo\n")
    git(["add", "demo.txt"], path)
    git(["commit", "-m", "demo approval"], path)
    patch = record.dir / "approved.patch"
    patch.write_bytes(b"demo patch")
    record.update(commit=git(["rev-parse", "HEAD"], path).strip(), patch=str(patch))
    return record


@pytest.mark.parametrize("change", ["extra_commit", "branch", "detached"])
def test_reopen_unexpected_head(pipeline_env: PipelineEnv, failed_approval: TaskRecord, change: str) -> None:
    record = failed_approval
    path = Path(record.meta["worktree"])
    commit = record.meta["commit"]
    if change == "extra_commit":
        git(["commit", "--allow-empty", "-m", "extra work"], path)
    elif change == "branch":
        git(["switch", "-c", "other"], path)
    else:
        git(["switch", "--detach"], path)
    head = git(["rev-parse", "HEAD"], path).strip()
    pipeline.reopen_task(record)
    assert git(["rev-parse", "HEAD"], path).strip() == head
    assert record.meta["commit"] == commit and Path(record.meta["patch"]).read_bytes() == b"demo patch"
    assert "undone_commit" not in record.events.read({"human"})[-1]
    pipeline.drive_task(pipeline_env.config, record)
    audit = record.events.read({"audit"})[-1]
    assert audit["head_moved"] and audit["violations"] == [f"HEAD moved from {record.meta['base_commit']} to {head}"]
    assert record.events.read({"state"})[-1]["reason"] == "audit_violation"


def test_reopen_reset_failure(pipeline_env: PipelineEnv, failed_approval: TaskRecord) -> None:
    record = failed_approval
    path = Path(record.meta["worktree"])
    lock = Path(git(["rev-parse", "--path-format=absolute", "--git-path", "index.lock"], path).strip())
    lock.touch(exist_ok=False)
    try:
        with pytest.raises(StoreError, match="reset") as error:
            pipeline.reopen_task(record)
    finally:
        lock.unlink()
    assert record.id in str(error.value)
    assert pipeline_env.store.load(record.id).state == State.FAILED
    assert git(["rev-parse", "HEAD"], path).strip() == record.meta["commit"]
    assert Path(record.meta["patch"]).is_file()
    pipeline.reopen_task(record)
    assert record.state == State.QUEUED and record.meta["commit"] is None
    assert git(["rev-parse", "HEAD"], path).strip() == record.meta["base_commit"]


def test_reopen_retry_after_reset(pipeline_env: PipelineEnv, failed_approval: TaskRecord,
                                  monkeypatch: pytest.MonkeyPatch) -> None:
    record = failed_approval
    path = Path(record.meta["worktree"])
    commit = record.meta["commit"]
    patch = Path(record.meta["patch"])
    unlink = Path.unlink

    def deny_patch_delete(file: Path, missing_ok: bool = False) -> None:
        if file == patch:
            raise PermissionError("demo patch locked")
        unlink(file, missing_ok=missing_ok)

    with monkeypatch.context() as context:
        context.setattr(Path, "unlink", deny_patch_delete)
        with pytest.raises(StoreError, match="demo patch locked") as error:
            pipeline.reopen_task(record)
    assert record.id in str(error.value)
    record = pipeline_env.store.load(record.id)
    assert record.state == State.FAILED and record.meta["commit"] == commit
    assert git(["rev-parse", "HEAD"], path).strip() == record.meta["base_commit"]
    # A retry must leave the index alone when the reset already succeeded.
    git(["add", "demo.txt"], path)
    pipeline.reopen_task(record, by="auto")
    assert git(["diff", "--cached", "--name-only"], path).strip() == "demo.txt"
    assert record.state == State.QUEUED and record.meta["commit"] is None
    assert record.meta["patch"] is None and not patch.exists()
    assert record.events.read({"recovery"})[-1]["undone_commit"] == commit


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


def test_reopen_integrating(failed_approval: TaskRecord) -> None:
    failed_approval.update(integrating={"branch": "dev/demo"})
    with pytest.raises(StoreError, match="resume the run"):
        pipeline.reopen_task(failed_approval)


@pytest.mark.parametrize("switch", [False, True])
def test_failed_rework_reopens_with_comments(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                             switch: bool) -> None:
    env = pipeline_env
    record = env.run()
    session = record.meta["session"]
    ops.review(env.config, env.store, record.id, verdict="changes_requested", comments="Undo demo edit", by="api")
    monkeypatch.setenv("FAKE_CODEX_MODE", "fail")
    root = Path(record.meta["worktree"])
    protected = root / "protected.txt"
    original = pipeline._TaskDriver._run_worker_turn

    def partial_edit(driver: pipeline._TaskDriver, prompt: str, cwd: Path) -> pipeline.WorkerTurn:
        protected.write_bytes(b"unfinished")
        return original(driver, prompt, cwd)

    monkeypatch.setattr(pipeline._TaskDriver, "_run_worker_turn", partial_edit)
    record = pipeline.drive_task(env.config, env.store.load(record.id))
    assert record.state == State.FAILED and record.meta["review_pending"]
    if switch:
        env.config.workers["toy"] = replace(env.config.codex, name="toy")
        env.config.profiles["deep"] = replace(env.config.profile("deep"), worker="toy")
    ops.reopen(env.config, env.store, record.id, profile="deep", by="api",
               launch=lambda task: 123, run_schedule=lambda *args, **kwargs: [])
    record = env.store.load(record.id)
    assert record.meta["session"] == (None if switch else session)
    assert record.meta["resume_mode"] == "rework"
    monkeypatch.setenv("FAKE_CODEX_MODE", "fixed")

    def repair(driver: pipeline._TaskDriver, prompt: str, cwd: Path) -> pipeline.WorkerTurn:
        assert cwd == root
        before = driver.record.events.read({"audit"})[-1]
        assert before["before_rework"] and before["forbidden"] == ["protected.txt"]
        protected.write_bytes((env.config.project("demo").repo / protected.name).read_bytes())
        return original(driver, prompt, cwd)

    monkeypatch.setattr(pipeline._TaskDriver, "_run_worker_turn", repair)
    pipeline.drive_task(env.config, record)
    assert record.state == State.AWAITING_REVIEW and not record.meta["review_pending"]
    assert record.round == 3 and Path(record.meta["worktree"]) == root
    first, failed, retry = env.history()
    assert "Undo demo edit" in failed["stdin"] and "Undo demo edit" in retry["stdin"]
    assert retry["stdin"].startswith(first["stdin"]) == switch
    assert (retry["argv"][1] == "resume") != switch
    after = record.events.read({"audit"})[-1]
    assert not after["violations"] and after["round_changed"] == ["answer.txt"]
