from dataclasses import replace
from datetime import UTC, datetime, timedelta
import ast
import json
from pathlib import Path
import threading
from typing import Any
from unittest.mock import Mock, patch

import psutil
import pytest

from orch import autopilot, cli, integration, ops, pipeline, prepare, proc, verified
from orch.config import BuildSpec, CheckSpec, MERGE_METHODS, PrepareSpec, TestSpec as CommandTest
from orch.events import EventLog
from orch.integration import IntegrationBranch, IntegrationError
from orch.locks import FileLock, LockError, test_lock_path as project_lock_path
from orch.runner import CheckResult
from orch.states import State
from orch.store import TaskRecord
from orch.taskspec import parse_task
from orch.worktree import Worktree, WorktreeError, commit_tree, create_worktree, git
from test_approve import allow_yes
from test_autopilot import plan
from test_pipeline import PipelineEnv, configure_install, pipeline_env, set_acceptance, unstable_command


def tip(directory: Path, ref: str = "HEAD") -> str:
    return git(["rev-parse", "--verify", ref], directory).strip()


@pytest.fixture
def registered(pipeline_env: PipelineEnv) -> IntegrationBranch:
    return integration.create(pipeline_env.config, "demo", "M1", by="planner")


@pytest.fixture
def ready(pipeline_env: PipelineEnv, registered: IntegrationBranch) -> tuple[TaskRecord, Worktree]:
    env = pipeline_env
    project = env.config.project("demo")
    record = env.store.create(parse_task(env.spec), "quick")
    wt = create_worktree(project.repo, project.worktree_root, record.id, registered.branch)
    record.update(state="awaiting_human", repo=str(wt.repo), worktree=str(wt.path), branch=wt.branch,
                  base_commit=wt.base_commit, base_branch=registered.branch)
    (wt.path / "answer.txt").write_text("fixed\n", encoding="utf-8")
    record.events.append("audit", round=record.round, violations=[])
    record.events.append("review", verdict="pass")
    return record, wt


def test_registry_read_retries_permission_error(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    config = pipeline_env.config
    registry = integration._registry_path(config, config.project("demo"))
    read_text = Path.read_text
    attempts = 0

    def read_registry(path: Path, **kwargs: Any) -> str:
        nonlocal attempts
        if path == registry:
            attempts += 1
            if attempts == 1:
                raise PermissionError(path)
        return read_text(path, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_registry)
    assert integration.get(config, "demo", registered.branch) == registered
    assert attempts == 2


def test_branch_for(pipeline_env: PipelineEnv) -> None:
    project = pipeline_env.config.project("demo")
    project.integration_prefix = "milestone/"
    assert integration.branch_for(project, " --M.4_A  /  B!--") == "milestone/m.4_a-b"
    for invalid in ("?!", "a..b", ".hidden"):
        with pytest.raises(IntegrationError, match="demo/milestone/"):
            integration.branch_for(project, invalid)


def test_create_and_close(pipeline_env: PipelineEnv) -> None:
    config = pipeline_env.config
    project = config.project("demo")
    base = tip(project.repo)
    git(["switch", "-c", "unrelated"], project.repo)
    git(["commit", "--allow-empty", "-m", "different tip"], project.repo)
    entry = integration.create(config, "demo", "M1", by="planner")
    target = project.worktree_root / "_integration" / "dev-m1"
    assert (entry.base_branch, entry.base_commit, entry.worktree) == ("main", base, str(target))
    assert (entry.project, entry.milestone, entry.branch) == ("demo", "M1", "dev/m1")
    assert (entry.state, entry.created_by, entry.merges) == ("active", "planner", [])
    assert datetime.fromisoformat(entry.created)
    assert tip(target) == base and git(["branch", "--show-current"], target).strip() == entry.branch
    assert integration.create(config, "demo", "M1", by="another") == entry
    assert integration.list_branches(config) == integration.list_branches(config, "demo") == [entry]
    assert integration.assert_auto_merge_allowed(config, project, entry.branch) == entry
    assert integration.get(config, project, "other") is None

    integration.close(config, "demo", entry.branch, by="planner")
    assert integration.get(config, "demo", entry.branch) == replace(entry, state="closed")
    assert tip(target) == tip(project.repo, "refs/heads/dev/m1") == base
    with pytest.raises(IntegrationError, match="closed"):
        integration.create(config, "demo", "M1", by="again")
    with pytest.raises(IntegrationError, match="closed"):
        integration.assert_auto_merge_allowed(config, project, entry.branch)


def test_existing_unregistered_branch(pipeline_env: PipelineEnv) -> None:
    config = pipeline_env.config
    project = config.project("demo")
    git(["branch", "dev/m1"], project.repo)
    with pytest.raises(IntegrationError, match="dev/m1"):
        integration.create(config, "demo", "M1", by="planner")
    assert integration.get(config, "demo", "dev/m1") is None
    with pytest.raises(IntegrationError, match="unregistered"):
        integration.assert_auto_merge_allowed(config, "demo", "dev/m1")


def test_protected(pipeline_env: PipelineEnv) -> None:
    config = pipeline_env.config
    project = config.project("demo")
    project.protected_branches = ["dev/p*"]
    config.projects["other"] = replace(project, name="other", base_branch="dev/shared")
    config.projects["separate"] = replace(project, name="separate", repo=project.repo.parent / "elsewhere",
                                          base_branch="dev/m1")
    assert integration.is_protected(config, project, "main")
    assert not integration.is_protected(config, project, "dev/P1")
    assert not integration.is_protected(config, project, "dev/m1")
    for name in ("pattern", "shared"):
        with pytest.raises(IntegrationError, match="protected"):
            integration.create(config, "demo", name, by="planner")
        assert integration.get(config, project, "dev/" + name) is None


def test_forged_main_registration(pipeline_env: PipelineEnv, registered: IntegrationBranch) -> None:
    config = pipeline_env.config
    project = config.project("demo")
    project.protected_branches = []
    path = config.server.data_dir / "integration" / "demo.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["branches"]["main"] = dict(data["branches"][registered.branch], branch="main",
                                    worktree=str(project.repo))
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(IntegrationError, match="protected"):
        integration.assert_auto_merge_allowed(config, "demo", "main")


@pytest.mark.parametrize("problem", ["deleted", "missing", "switched"])
def test_guard_checks_git(pipeline_env: PipelineEnv, registered: IntegrationBranch, problem: str) -> None:
    config = pipeline_env.config
    project = config.project("demo")
    target = Path(registered.worktree)
    if problem == "missing":
        target.rename(target.with_name("moved"))
    else:
        git(["switch", "-c", "elsewhere"], target)
        if problem == "deleted":
            git(["branch", "-D", registered.branch], project.repo)
    with pytest.raises(IntegrationError, match="demo/dev/m1"):
        integration.assert_auto_merge_allowed(config, project, registered.branch)


@pytest.mark.parametrize("bad", ["{", "{}", '{"branches":[]}', '{"branches":{"dev/m1":{}}}'])
def test_corrupt_registry(pipeline_env: PipelineEnv, registered: IntegrationBranch, bad: str) -> None:
    config = pipeline_env.config
    path = config.server.data_dir / "integration" / "demo.json"
    path.write_text(bad, encoding="utf-8")
    with pytest.raises(IntegrationError, match="registry"):
        integration.assert_auto_merge_allowed(config, "demo", registered.branch)
    with pytest.raises(IntegrationError, match="registry"):
        integration.create(config, "demo", "M2", by="planner")
    assert path.read_text(encoding="utf-8") == bad


@pytest.mark.parametrize("method", MERGE_METHODS)
def test_merge_task(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                    ready: tuple[TaskRecord, Worktree], method: str) -> None:
    env = pipeline_env
    record, wt = ready
    project = env.config.project("demo")
    project.merge_method = method
    project.delete_branch_after_merge = True
    project.build = BuildSpec(env.command)
    project.tests = [CommandTest("unit", env.command), CommandTest("smoke", env.command)]
    target = Path(registered.worktree)
    if method == "rebase":
        git(["commit", "--allow-empty", "-m", "advance integration"], target)
    result = integration.merge_task(env.config, env.store, record.id, by="planner")
    record = env.store.load(record.id)
    assert result.ok and result.verified and result.failure is None
    assert (result.task, result.branch, result.commit) == (record.id, registered.branch, record.meta["commit"])
    assert result.merge_commit == record.meta["merge_commit"] == tip(target)
    assert record.meta["merged"] and record.state == State.MERGED
    assert record.meta["merged_via"] == method and Path(record.meta["merge_dir"]) == target
    assert record.meta["integration_branch"] == registered.branch
    assert result.logs == [str(record.dir / "integration" / f"verify.{name}.log")
                           for name in ("build", "unit", "smoke")]
    assert all("sample warning" in Path(log).read_text(encoding="utf-8") for log in result.logs)
    assert (target / "answer.txt").read_text(encoding="utf-8") == "fixed\n"
    assert tip(wt.repo, "refs/heads/main") == registered.base_commit
    assert record.meta["worktree_removed"] and not wt.path.exists()
    assert not record.meta["branch_deleted"] and not record.meta["branch_delete_pending"]
    assert tip(wt.repo, wt.branch) == result.commit
    assert not record.events.read({"human"})
    merged, = record.events.read({"merge"})
    assert (merged["by"], merged["source"], merged["base"], merged["method"]) == (
        "planner", "integration", registered.branch, method)
    assert (merged["commit"], merged["merge_commit"], merged["verified"]) == (
        result.commit, result.merge_commit, True)
    entry = integration.get(env.config, "demo", registered.branch)
    assert entry
    merge, = entry.merges
    assert datetime.fromisoformat(merge["ts"]) <= datetime.fromisoformat(merged["ts"])
    assert merge == dict(task=record.id, commit=result.commit, merge_commit=result.merge_commit,
                         verified=True, ts=merge["ts"], reused_from=None)
    prior = verified.find(env.config.server.data_dir, project.name, tip(target, "HEAD^{tree}"),
                          project.check_list(), prepare.digest(project.prepare, target))
    assert prior and prior.source == "integration" and prior.task == record.id
    plan(env, {"id": record.id})
    accepted = integration.accept(env.config, env.store, "demo", registered.branch, by="cli")
    assert accepted["deleted_branches"] == [wt.branch, registered.branch] and not accepted["warnings"]
    assert not git(["branch", "--list", wt.branch, registered.branch], wt.repo)
    assert env.store.load(record.id).meta["branch_deleted"]


def test_merge_check_exits_during_cleanup(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                         ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, _ = ready
    env.config.project("demo").checks = [CheckSpec("unit", env.command)]
    run = integration.runner.run_check
    check = Mock(pid=123456789)
    check.create_time.return_value = 42
    # The spawn callback records the PID, then it disappears between cleanup's two lookups.
    lookups = Mock(side_effect=[check, check, psutil.NoSuchProcess(check.pid)])

    def lookup(pid: int) -> psutil.Process:
        return lookups() if pid == check.pid else psutil.Process(pid)

    def run_check(spec: CheckSpec, cwd: Path, log: Path, **kwargs: Any) -> CheckResult:
        spawned = kwargs["on_spawn"]
        kwargs["on_spawn"] = lambda pid: spawned(check.pid)
        return run(spec, cwd, log, **kwargs)

    with patch.object(proc, "psutil", wraps=psutil) as ps, patch.object(integration.runner, "run_check", run_check):
        ps.Process.side_effect = lookup
        ps.NoSuchProcess = psutil.NoSuchProcess
        ps.AccessDenied = psutil.AccessDenied
        ps.Error = psutil.Error
        result = integration.merge_task(env.config, env.store, record.id)
    assert lookups.call_count == 3
    assert result.ok and result.verified
    entry = integration.get(env.config, "demo", registered.branch)
    assert entry and entry.busy is None


@pytest.mark.parametrize("detected", [False, True])
@pytest.mark.parametrize("keep,edited", [(False, False), (False, True), (True, False), (True, True)])
def test_approved_worktree_cleanup(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                   ready: tuple[TaskRecord, Worktree], keep: bool, edited: bool,
                                   detected: bool, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record, wt = ready
    args = env.config, env.store, record.id
    approval = ops.approve(*args, by="cli", keep_worktree=keep)
    target = Path(registered.worktree)
    if edited:
        (wt.path / "answer.txt").write_bytes(b"later")
        (wt.path / "new.txt").write_bytes(b"new")
    if detected:
        git(["merge", "--ff-only", approval.commit], target)
    assert integration.merge_task(*args).ok
    final = env.store.load(record.id)
    assert final.state == State.MERGED and (final.meta["merged_via"] == "detected") == detected
    assert (target / "answer.txt").read_text(encoding="utf-8") == "fixed\n" and not (target / "new.txt").exists()
    assert wt.path.exists() == (keep or edited)
    if edited:
        assert (wt.path / "answer.txt").read_bytes() == b"later"
        assert (wt.path / "new.txt").read_bytes() == b"new"
        if not keep:
            assert final.meta["worktree_removed"] is False
            error = record.events.read({"error"})[-1]
            assert error["reason"] == "worktree_kept" and error["path"] == str(wt.path)
            warning = capsys.readouterr().err
            assert "Warning:" in warning and str(wt.path) in warning


def test_worktree_comparison_failure(pipeline_env: PipelineEnv, ready: tuple[TaskRecord, Worktree]) -> None:
    record, wt = ready
    args = pipeline_env.config, pipeline_env.store, record.id
    ops.approve(*args, by="cli")
    with patch.object(ops, "_has_extra_changes", side_effect=WorktreeError("cannot compare")):
        assert integration.merge_task(*args).ok
    assert wt.path.is_dir() and pipeline_env.store.load(record.id).meta["worktree_removed"] is False
    error = record.events.read({"error"})[-1]
    assert error["reason"] == "worktree_kept" and "cannot compare" in error["message"]


@pytest.mark.parametrize("method", ["merge-commit", "squash", "rebase"])
def test_reuse_task_verification(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                 method: str, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    configure_install(env, "protected.txt")
    project = env.config.project("demo")
    project.merge_method = method
    spec = env.spec.read_text(encoding="utf-8")
    env.spec.write_text(spec.replace("id: T1", f"id: T1\nbase_branch: {registered.branch}"), encoding="utf-8")
    record = env.run()
    assert record.state == State.AWAITING_REVIEW
    record.update(state="awaiting_human")
    record.events.append("review", verdict="pass")
    path, = (env.config.server.data_dir / "verified/demo").glob("*.json")
    original = json.loads(path.read_text(encoding="utf-8"))
    origin = dict(task=record.id, round=record.round, ts=original["ts"])

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("verification was already completed")

    monkeypatch.setattr(integration.runner, "run_check", unexpected)
    monkeypatch.setattr(prepare, "run", unexpected)
    result = integration.merge_task(env.config, env.store, record.id, reuse=True)
    assert result.ok and result.verified and result.reused_from == origin and not result.logs
    assert env.store.load(record.id).state == State.MERGED
    event, = record.events.read({"merge"})
    assert event["verified"] and event["reused_from"] == origin
    entry = integration.get(env.config, "demo", registered.branch)
    assert entry is not None
    merge, = entry.merges
    assert merge["verified"] and merge["reused_from"] == origin
    assert json.loads(path.read_text(encoding="utf-8")) == original


@pytest.mark.parametrize("reason", ["content", "checks", "prepare", "expired", "manual", "flaky"])
def test_verification_miss(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                           ready: tuple[TaskRecord, Worktree], reason: str) -> None:
    env = pipeline_env
    record, wt = ready
    project = env.config.project("demo")
    project.checks = [CheckSpec("lint", env.command)]
    if reason == "prepare":
        configure_install(env, "protected.txt")
    tree = commit_tree(wt, exclude=set(), exclude_globs=[])
    verified.write(env.config.server.data_dir, project.name, tree, project.check_list(),
                   prepare.digest(project.prepare, wt.path), task=record.id, round=1, source="task")
    target = Path(registered.worktree)
    if reason == "content":
        path = target / "protected.txt"
        path.write_bytes(path.read_bytes().replace(b"original", b"Original"))
        git(["commit", "-am", "one byte"], target)
    elif reason == "checks":
        project.checks[0] = replace(project.checks[0], exclusive=True)
    elif reason == "prepare":
        project.prepare[0].cmd += " extra"
    elif reason == "flaky":
        record.update(round=1)
        record.events.append("audit", round=1, violations=[])
        record.events.append("check", round=1, name="unit", ok=True, flaky=True, attempts=2)
    elif reason == "expired":
        path, = (env.config.server.data_dir / "verified/demo").glob("*.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        data["ts"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        path.write_text(json.dumps(data), encoding="utf-8")
    result = integration.merge_task(env.config, env.store, record.id, reuse=reason != "manual")
    assert result.ok and result.verified and result.reused_from is None
    if reason == "prepare":
        assert [Path(log).name for log in result.logs] == ["verify.prepare.log", "verify.installed.log"]
    else:
        assert len(result.logs) == 1 and "sample warning" in Path(result.logs[0]).read_text(encoding="utf-8")
    assert record.events.read({"merge"})[-1]["reused_from"] is None


def test_untracked_integration_output_is_not_recorded(pipeline_env: PipelineEnv,
                                                       ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, _ = ready
    env.config.project("demo").checks = [
        CheckSpec("output", '''{python} -c "from pathlib import Path; Path('out.txt').touch()"''')
    ]
    result = integration.merge_task(env.config, env.store, record.id)
    assert result.ok and result.verified
    assert not (env.config.server.data_dir / "verified").exists()


def test_skip_verification(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                           ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, wt = ready
    env.config.project("demo").build = BuildSpec('{python} -c "raise SystemExit(1)"')
    result = integration.merge_task(env.config, env.store, record.id, verify=False)
    assert result.ok and not result.verified and not result.logs
    assert not integration.get(env.config, "demo", registered.branch).merges[0]["verified"]
    assert not wt.path.exists() and tip(wt.repo, wt.branch) == result.commit


@pytest.mark.parametrize("problem", ["state", "review", "base", "dirty"])
def test_refused_before_approval(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                 ready: tuple[TaskRecord, Worktree], problem: str) -> None:
    env = pipeline_env
    record, wt = ready
    if problem == "state":
        record.update(state="awaiting_review")
    elif problem == "review":
        record.events.append("review", verdict="changes_requested")
    elif problem == "base":
        record.update(base_branch="main")
    else:
        (Path(registered.worktree) / "answer.txt").write_bytes(b"keep me")
    with pytest.raises(IntegrationError, match="demo/"):
        integration.merge_task(env.config, env.store, record.id)
    assert env.store.load(record.id).meta == record.meta
    assert tip(wt.path) == tip(Path(registered.worktree)) == registered.base_commit
    assert not record.events.read({"human", "merge"})


@pytest.mark.parametrize("failures", [1, 2])
def test_integration_retry(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                           ready: tuple[TaskRecord, Worktree], failures: int) -> None:
    env = pipeline_env
    record, _ = ready
    project = env.config.project("demo")
    project.checks = [CheckSpec("balance", env.command, run="requested"),
                      CheckSpec("unit", unstable_command(env, failures), retry=1, exclusive=True)]
    target = Path(registered.worktree)
    pre = tip(target)
    result = integration.merge_task(env.config, env.store, record.id)
    assert [Path(path).name for path in result.logs] == ["verify.unit.log", "verify.unit.retry.log"]
    event, = record.events.read({"check"})
    assert event["source"] == "integration" and event["attempts"] == 2
    assert event["log_path"] == result.logs[1] and event["first_failure"]["log_path"] == result.logs[0]
    assert not (env.config.server.data_dir / "verified").exists()
    if failures == 1:
        assert result.ok and result.verified and tip(target) == result.merge_commit != pre
        assert event["ok"] and event["flaky"]
        assert "Integration check unit: passed (flaky)" in pipeline.build_report(env.store.load(record.id))
    else:
        assert result.failure == "integration_verify_failed" and tip(target) == pre
        assert not event["ok"] and event["exit"] == 2 and "flaky" not in event
        error = record.events.read({"error"})[-1]
        assert "failed twice" in error["message"] and error["log"] == result.logs[1]


@pytest.mark.parametrize("step", ["build", "unit", "lint"])
def test_verify_failed(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                       ready: tuple[TaskRecord, Worktree], step: str) -> None:
    env = pipeline_env
    record, wt = ready
    project = env.config.project("demo")
    fail = '{python} -c "raise SystemExit(1)"'
    if step == "lint":
        project.checks = [CheckSpec("types", env.command), CheckSpec("lint", fail, exclusive=True),
                          CheckSpec("unit", env.command, exclusive=True)]
    else:
        project.build = BuildSpec(fail if step == "build" else env.command)
        project.tests = [CommandTest("unit", fail), CommandTest("smoke", env.command)]
    target = Path(registered.worktree)
    git(["commit", "--allow-empty", "-m", "keep earlier integration work"], target)
    pre = tip(target)
    result = integration.merge_task(env.config, env.store, record.id)
    assert not result.ok and not result.verified and result.failure == "integration_verify_failed"
    assert tip(target) == pre and tip(wt.repo) == registered.base_commit
    assert not git(["status", "--porcelain"], target)
    record = env.store.load(record.id)
    assert record.state == State.FAILED and record.events.read({"state"})[-1]["reason"] == result.failure
    error = record.events.read({"error"})[-1]
    assert (error["reason"], error["branch"], error["step"]) == (result.failure, registered.branch, step)
    assert Path(error["log"]).is_file() and error["log"] in result.logs
    expected = {"build": ["build"], "unit": ["build", "unit"], "lint": ["types", "lint"]}
    assert [Path(log).name for log in result.logs] == [f"verify.{name}.log" for name in expected[step]]
    assert not project_lock_path(env.config.server.data_dir, project.name).exists()
    assert not record.events.read({"human", "merge"}) and not record.meta["merged"]
    assert tip(wt.path) == result.commit
    assert integration.get(env.config, "demo", registered.branch).merges == []


def fail_integration_check(env: PipelineEnv, record: TaskRecord) -> TaskRecord:
    record.update(session="demo-session", round=1)
    record.events.append("audit", round=1, violations=[])
    project = env.config.project("demo")
    project.build = BuildSpec('{python} -c "raise SystemExit(1)"')
    result = integration.merge_task(env.config, env.store, record.id)
    if result.failure == "audit_violation":
        args = env.config, env.store, record.id
        preview = ops.approval_preview(*args)
        assert len(preview.findings) == 1 and preview.findings[0].key.startswith("history:")
        ops.approve(*args, by="cli", permits=preview.permits)
        result = integration.merge_task(*args)
    assert result.failure == "integration_verify_failed"
    project.build = BuildSpec(env.command)
    return env.store.load(record.id)


@pytest.mark.parametrize("needs_fix", [False, True])
def test_reopen_and_merge_again(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                ready: tuple[TaskRecord, Worktree], monkeypatch: pytest.MonkeyPatch,
                                needs_fix: bool) -> None:
    env = pipeline_env
    record, wt = ready
    target = Path(registered.worktree)
    # Seed a tracked file to delete, leaving the fixture's answer edit unstaged.
    deleted = wt.path / "old.txt"
    deleted.write_bytes(b"old\n")
    git(["add", "old.txt"], wt.path)
    git(["commit", "-m", "seed old file"], wt.path)
    git(["merge", "--ff-only", wt.branch], target)
    base = tip(wt.path)
    record.update(base_commit=base)
    deleted.unlink()
    added = wt.path / "new.bin"
    added.write_bytes(b"\x00\xff\r\n")
    answer = wt.path / "answer.txt"
    if needs_fix:
        answer.write_bytes(b"broken demo answer\n")
        monkeypatch.setenv("FAKE_CODEX_MODE", "fixed")

    record = fail_integration_check(env, record)
    commit = record.meta["commit"]
    patch = record.dir / "approved.patch"
    assert tip(wt.path) == commit and patch.is_file()
    before = answer.read_bytes(), added.read_bytes()
    assert not deleted.exists()
    pipeline.reopen_task(record)
    assert tip(wt.path) == record.meta["base_commit"] == base
    assert not git(["diff", "--cached", "--name-only"], wt.path)
    assert (answer.read_bytes(), added.read_bytes()) == before and not deleted.exists()
    assert record.meta["commit"] is None and record.meta["patch"] is None and not patch.exists()
    assert record.events.read({"human"})[-1]["undone_commit"] == commit

    pipeline.drive_task(env.config, record)
    assert record.state == State.AWAITING_REVIEW and tip(wt.path) == base
    audits = [event for event in record.events.read({"audit"}) if "changed" in event]
    assert audits[0]["changed"] == ["answer.txt", "new.bin", "old.txt"]
    assert all(not event["violations"] for event in audits)
    integration_check, *checks = record.events.read({"check"})
    assert integration_check["source"] == "integration" and not integration_check["ok"]
    assert [(event["name"], event["ok"]) for event in checks] == (
        [("build", False), ("build", True)] if needs_fix else [("build", True)])
    turns = record.events.read({"agent_turn"})
    assert [event["round"] for event in turns] == ([3] if needs_fix else [])

    ops.review(env.config, env.store, record.id, verdict="pass", by="planner")
    result = integration.merge_task(env.config, env.store, record.id)
    assert result.ok and result.verified and env.store.load(record.id).state == State.MERGED
    assert patch.read_bytes().startswith(f"From {result.commit} ".encode("ascii"))
    assert git(["show", "HEAD:answer.txt"], target).strip() == "fixed"
    if needs_fix:
        assert result.commit != commit


def test_reopen_rebased_approval(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, wt = ready
    env.config.project("demo").merge_method = "rebase"
    target = Path(registered.worktree)
    (target / "other.txt").write_bytes(b"other work\n")
    git(["add", "other.txt"], target)
    git(["commit", "-m", "advance integration"], target)
    parent = tip(target)
    record = fail_integration_check(env, record)
    assert parent != record.meta["base_commit"]
    assert tip(wt.path, "HEAD^1") == wt.base_commit
    pipeline.reopen_task(record)
    assert tip(wt.path) == record.meta["base_commit"] == wt.base_commit
    pipeline.drive_task(env.config, record)
    audit = record.events.read({"audit"})[-1]
    assert not audit["violations"] and audit["changed"] == ["answer.txt"]


@pytest.mark.parametrize(("method", "at_parent"), [("merge-commit", False), ("rebase", False),
                                                   ("merge-commit", True)])
def test_reopen_keeps_worker_commit_visible(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                            ready: tuple[TaskRecord, Worktree], method: str,
                                            at_parent: bool) -> None:
    env = pipeline_env
    record, wt = ready
    env.config.project("demo").merge_method = method
    (wt.path / "worker.txt").write_bytes(b"worker change\n")
    git(["add", "worker.txt"], wt.path)
    git(["commit", "-m", "worker commit"], wt.path)
    if method == "rebase":
        git(["commit", "--allow-empty", "-m", "advance integration"], Path(registered.worktree))
    record = fail_integration_check(env, record)
    commit = record.meta["commit"]
    patch = Path(record.meta["patch"])
    contents = patch.read_bytes()
    assert tip(wt.path) == commit
    if at_parent:
        git(["reset", "--mixed", "HEAD^1"], wt.path)
    head = tip(wt.path)

    pipeline.reopen_task(record)
    pipeline.drive_task(env.config, record)
    assert tip(wt.path) == head and record.meta["commit"] == commit
    assert record.meta["base_commit"] == wt.base_commit
    assert record.meta["patch"] == str(patch) and patch.read_bytes() == contents
    assert "undone_commit" not in record.events.read({"human"})[-1]
    audit = record.events.read({"audit"})[-1]
    assert audit["head_moved"] and "worker.txt" in audit["changed"]
    assert record.events.read({"state"})[-1]["reason"] == "audit_violation"
    assert "worker.txt" in (record.dir / "report.md").read_text(encoding="utf-8")


def test_reopen_original_parent_after_base_deleted(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                                   ready: tuple[TaskRecord, Worktree]) -> None:
    record, wt = ready
    record = fail_integration_check(pipeline_env, record)
    git(["switch", "--detach"], Path(registered.worktree))
    git(["branch", "-D", registered.branch], wt.repo)
    pipeline.reopen_task(record)
    assert tip(wt.path) == record.meta["base_commit"] == wt.base_commit
    assert record.state == State.QUEUED and record.meta["commit"] is None


@pytest.mark.parametrize("base", ["advanced", "deleted", "missing"])
def test_reopen_rebased_parent_requires_base_history(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                                     ready: tuple[TaskRecord, Worktree], base: str) -> None:
    env = pipeline_env
    record, wt = ready
    env.config.project("demo").merge_method = "rebase"
    target = Path(registered.worktree)
    git(["commit", "--allow-empty", "-m", "advance integration"], target)
    parent = tip(target)
    record = fail_integration_check(env, record)
    # Simulate a pre-upgrade rebase that moved the task branch.
    git(["rebase", parent], wt.path)
    commit = tip(wt.path)
    record.update(commit=commit)
    assert tip(wt.path, "HEAD^1") == parent != wt.base_commit
    if base == "advanced":
        git(["commit", "--allow-empty", "-m", "later integration work"], target)
    elif base == "deleted":
        git(["switch", "--detach"], target)
        git(["branch", "-D", registered.branch], wt.repo)
    else:
        record.meta.pop("base_branch")
    pipeline.reopen_task(record)
    if base == "advanced":
        assert tip(wt.path) == record.meta["base_commit"] == parent
        assert record.meta["commit"] is None
    else:
        assert tip(wt.path) == record.meta["commit"] == commit
        assert record.meta["base_commit"] == wt.base_commit


@pytest.mark.parametrize("method", ["merge-commit", "squash", "rebase"])
def test_conflict(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                  ready: tuple[TaskRecord, Worktree], method: str) -> None:
    env = pipeline_env
    record, wt = ready
    env.config.project("demo").merge_method = method
    target = Path(registered.worktree)
    (target / "answer.txt").write_bytes(b"conflicting change\n")
    git(["commit", "-am", "other integration work"], target)
    pre = tip(target)
    result = integration.merge_task(env.config, env.store, record.id)
    assert not result.ok and not result.verified and result.failure == "integration_conflict"
    assert env.store.load(record.id).state == State.FAILED
    assert record.events.read({"state"})[-1]["reason"] == result.failure
    assert tip(target) == pre and tip(wt.repo) == registered.base_commit
    assert not git(["rev-parse", "--verify", "MERGE_HEAD"], target, check=False)
    assert not git(["status", "--porcelain"], target)
    assert wt.path.exists() and not record.events.read({"human", "merge"})
    assert integration.get(env.config, "demo", registered.branch).merges == []


def test_guard_rechecked_after_approval(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                        ready: tuple[TaskRecord, Worktree], monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    record, wt = ready
    approve = integration.ops._commit_reviewed

    def revoke_after_approval(*args: Any, **kwargs: Any) -> str:
        approval = approve(*args, **kwargs)
        env.config.project("demo").protected_branches.append(registered.branch)
        return approval

    monkeypatch.setattr(integration.ops, "_commit_reviewed", revoke_after_approval)
    with pytest.raises(IntegrationError, match="protected"):
        integration.merge_task(env.config, env.store, record.id)
    assert tip(wt.repo) == tip(Path(registered.worktree)) == registered.base_commit
    assert not record.events.read({"human", "merge"})


def test_verify_exclusive_groups(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    project.checks = [CheckSpec(name, '{python} -c "print(123)"', exclusive=name != "lint")
                      for name in ("unit", "smoke", "lint", "demo")]
    path = project_lock_path(env.config.server.data_dir, project.name)
    original_enter = FileLock.__enter__
    original_check = integration.runner.run_check
    calls: list[str] = []

    def enter(lock: FileLock) -> FileLock:
        if lock.path == path:
            calls.append("lock")
        return original_enter(lock)

    def run_check(check: CheckSpec, target: Path, log: Path, **kwargs: Any) -> CheckResult:
        assert path.exists() == check.exclusive
        calls.append(check.name)
        return original_check(check, target, log, **kwargs)

    monkeypatch.setattr(FileLock, "__enter__", enter)
    monkeypatch.setattr(integration.runner, "run_check", run_check)
    assert integration._verify(env.config, project, project.repo, env.root / "logs", []) is None
    assert calls == ["lock", "unit", "smoke", "lint", "lock", "demo"]
    assert not path.exists()


def test_verify_lock_error_names_check(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    project.checks = [CheckSpec("types", '{python} -c "print(123)"'),
                      CheckSpec("unit", env.command, exclusive=True),
                      CheckSpec("smoke", env.command, exclusive=True)]

    def unavailable(lock: FileLock) -> FileLock:
        assert lock.path == project_lock_path(env.config.server.data_dir, project.name)
        raise LockError("lock unavailable")

    monkeypatch.setattr(FileLock, "__enter__", unavailable)
    logs: list[str] = []
    failure = integration._verify(env.config, project, project.repo, env.root / "logs", logs)
    assert failure == ("unit", logs[-1], "lock unavailable")
    assert Path(logs[-1]).read_text(encoding="utf-8") == "lock unavailable"
    assert len(logs) == 2 and Path(logs[0]).name == "verify.types.log"


def test_restore_refuses_another_branch(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                    ready: tuple[TaskRecord, Worktree], monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    record, wt = ready
    project = env.config.project("demo")
    project.tests = [CommandTest("unit", '{python} -c "raise SystemExit(1)"')]
    run_check = integration.runner.run_check

    def switch_checkout(test: CheckSpec, target: Path, log: Path, **kwargs: Any) -> CheckResult:
        lock_path = env.config.server.data_dir / "integration" / "demo.dev-m1.lock"
        with FileLock(lock_path, timeout=0) as competing:
            assert not competing.acquired
        git(["switch", "-c", "release/other"], target)
        return run_check(test, target, log, **kwargs)

    monkeypatch.setattr(integration.runner, "run_check", switch_checkout)
    with pytest.raises(IntegrationError, match="expected branch"):
        integration.merge_task(env.config, env.store, record.id)
    assert tip(wt.repo, "refs/heads/release/other") != registered.base_commit
    assert tip(wt.repo, registered.branch) == registered.base_commit
    assert git(["branch", "--show-current"], Path(registered.worktree)).strip() == "release/other"
    assert env.store.load(record.id).state == State.FAILED


def test_no_cli_or_web_entry_point() -> None:
    package = Path(integration.__file__).parent
    for source in [package / "cli.py", *(package / "web").rglob("*.py")]:
        assert "merge_task" not in source.read_text(encoding="utf-8-sig")


@pytest.fixture
def milestone_merge(pipeline_env: PipelineEnv, ready: tuple[TaskRecord, Worktree]) -> TaskRecord:
    record, _ = ready
    plan(pipeline_env, {"id": record.id})
    record.update(review_rounds=2, tokens_billable=137)
    (record.dir / "planner_notes.md").write_text("Passed review", encoding="utf-8")
    integration.merge_task(pipeline_env.config, pipeline_env.store, record.id)
    return pipeline_env.store.load(record.id)


def test_old_merge_entry(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                         milestone_merge: TaskRecord) -> None:
    env = pipeline_env
    path = integration._registry_path(env.config, env.config.project("demo"))
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["branches"][registered.branch]["merges"][0]["reused_from"]
    path.write_text(json.dumps(data), encoding="utf-8")
    view = integration.acceptance(env.config, env.store, "demo", registered.branch)
    assert view["tasks"][0]["reused_from"] is None and view["warning"] is None


def test_accept_milestone(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                          milestone_merge: TaskRecord) -> None:
    env, record = pipeline_env, milestone_merge
    repo = env.config.project("demo").repo
    record.events.append("review", verdict="pass", open_issues=[{"for": "Later", "text": "Check parser."}])
    # Exercise the base checkout lookup when the primary worktree is on another branch.
    git(["switch", "-c", "elsewhere"], repo)
    target = env.root / "base-checkout"
    git(["worktree", "add", str(target), "main"], repo)
    run_dir = env.config.server.data_dir / "autopilot/demo/m1"
    run_dir.mkdir(parents=True)
    state = dict(project="demo", milestone="M1", branch=registered.branch, status="completed",
                 stop_reason="completed", usage={"worker_tokens": 137}, budgets={"worker_token_budget": 400})
    (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    args = (env.config, env.store, "demo", registered.branch)
    view = integration.acceptance(*args)
    assert json.loads(json.dumps(view)) == view
    assert view["state"] == "active" and view["ready"] and view["blocking"] == view["incomplete"] == []
    assert view["run"] == dict(state, dead=False, alive=False)
    assert view["commits"][0]["sha"] == tip(repo, registered.branch) and not view["truncated"]
    assert view["files_changed"] == 1 and "answer.txt" in view["diffstat"]
    assert view["plan_items"] == [dict(id=record.id, title=record.id + " title", state="merged")]
    assert view["tasks"] == [dict(task=record.id, title=record.meta["title"], commit=record.meta["commit"],
                                  merge_commit=record.meta["merge_commit"], verified=True, reused_from=None,
                                  review_rounds=2, method=record.meta["merged_via"], by="autopilot",
                                  last_review_verdict="pass", notes_path=str(record.dir / "planner_notes.md"),
                                  tokens_billable=137)]
    result = integration.accept(*args, by="tui")
    sha = tip(target)
    assert result == dict(merge_commit=sha, merge_dir=str(target),
                          deleted_branches=[record.meta["branch"], registered.branch], warnings=[])
    assert git(["log", "-1", "--format=%s"], target).strip() == "Accept M1: merge dev/m1"
    assert tip(repo, "main^2") == view["commits"][0]["sha"]
    assert not git(["branch", "--list", registered.branch], repo)
    accepted = integration.acceptance(*args)
    assert accepted["commits"] == view["commits"] and accepted["diffstat"] == view["diffstat"]
    assert accepted["open_issue_count"] == 1 and accepted["open_issues"] == view["open_issues"]
    assert accepted["open_issues"][0]["delivery"] == "goes to Later"
    assert accepted["files_changed"] == 1 and not accepted["ready"]
    assert tip(repo) == registered.base_commit and not Path(registered.worktree).exists()
    closed = integration.get(env.config, "demo", registered.branch)
    assert closed and closed.state == "closed" and closed.accepted
    assert datetime.fromisoformat(closed.accepted["ts"])
    assert closed.accepted == dict(by="tui", merge_commit=sha, ts=closed.accepted["ts"], partial=False)
    event = record.events.read({"merge"})[-1]
    assert (event["by"], event["source"], event["base"], event["branch"], event["merge_commit"]) == (
        "tui", "acceptance", "main", registered.branch, sha)
    assert EventLog(run_dir / "events.jsonl", "M1").tail(1)[0]["step"] == "accepted"


@pytest.mark.parametrize(("problem", "reason"), [("closed", "closed"), ("live", "running"),
                         ("stopping", "stopping"), ("dirty", "uncommitted"), ("nowhere", "on branch"),
                         ("empty", "No commits"), ("missing", "missing worktree"), ("deleted", "Missing base")])
def test_acceptance_blockers(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                             problem: str, reason: str, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    args = env.config, env.store, "demo", registered.branch
    repo = env.config.project("demo").repo
    if problem != "empty":
        git(["commit", "--allow-empty", "-m", "milestone"], Path(registered.worktree))
    if problem == "closed":
        integration.close(env.config, "demo", registered.branch, by="cli")
    elif problem in {"live", "stopping"}:
        status = "running" if problem == "live" else "stopping"
        directory = env.config.server.data_dir / "autopilot/demo/m1"
        directory.mkdir(parents=True)
        (directory / "state.json").write_text(json.dumps(dict(project="demo", milestone="M1", status=status,
                                                              branch=registered.branch)), encoding="utf-8")
        monkeypatch.setattr(autopilot, "_alive", lambda run: True)
    elif problem == "dirty":
        (repo / "answer.txt").write_bytes(b"human edits")
    elif problem in {"nowhere", "missing", "deleted"}:
        git(["switch", "--detach"], repo)
        if problem == "missing":
            checkout = env.root / "missing-worktree"
            git(["worktree", "add", str(checkout), "main"], repo)
            checkout.rename(checkout.with_name("moved"))
        elif problem == "deleted":
            git(["branch", "-D", "main"], repo)
    view = integration.acceptance(*args)
    assert not view["ready"] and any(reason in msg for msg in view["blocking"])
    with pytest.raises(IntegrationError, match=reason):
        integration.accept(*args, by="cli", partial=True)
    assert tip(repo) == registered.base_commit


def test_missing_unaccepted_branch(pipeline_env: PipelineEnv, registered: IntegrationBranch) -> None:
    env = pipeline_env
    repo = env.config.project("demo").repo
    git(["worktree", "remove", registered.worktree], repo)
    git(["branch", "-D", registered.branch], repo)
    with pytest.raises(integration.UnknownIntegration, match="missing integration branch"):
        integration.acceptance(env.config, env.store, "demo", registered.branch)


@pytest.mark.parametrize("action", ["approve", "merge", "mark-merged", "squash"])
def test_accept_human_merge(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                            ready: tuple[TaskRecord, Worktree], action: str) -> None:
    env = pipeline_env
    record, wt = ready
    plan(env, {"id": record.id})
    args = env.config, env.store, record.id
    if action in ("approve", "squash"):
        if action == "squash":
            git(["commit", "--allow-empty", "-m", "advance integration"], Path(registered.worktree))
            env.config.project("demo").merge_method = "squash"
        ops.approve(*args, by="cli", merge=True)
    else:
        ops.approve(*args, by="cli")
        if action == "merge":
            ops.merge(*args, by="cli")
        else:
            git(["merge", "--no-ff", "--no-edit", wt.branch], Path(registered.worktree))
            ops.approve(*args, by="cli", mark_merged=True)

    merged = env.store.load(record.id)
    assert tip(wt.repo, wt.branch) == merged.meta["commit"]
    assert not merged.meta["branch_deleted"] and not merged.meta["branch_delete_pending"]
    view = integration.acceptance(env.config, env.store, "demo", registered.branch)
    task, = view["tasks"]
    assert not task["verified"] and task["method"] == merged.meta["merged_via"] and task["by"] == "cli"
    assert view["warning"] and view["ready"]
    result = integration.accept(env.config, env.store, "demo", registered.branch, by="cli")
    assert result["deleted_branches"] == [wt.branch, registered.branch] and not result["warnings"]
    assert not git(["branch", "--list", wt.branch, registered.branch], wt.repo)
    assert env.store.load(record.id).meta["branch_deleted"]


def test_keep_unverified_human_squash(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                       ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, wt = ready
    plan(env, {"id": record.id})
    git(["commit", "--allow-empty", "-m", "advance integration"], Path(registered.worktree))
    env.config.project("demo").merge_method = "squash"
    ops.approve(env.config, env.store, record.id, by="cli", merge=True)
    # The source matches the branch tip, but the recorded merge is outside the accepted history.
    source = tip(wt.repo, wt.branch)
    record.update(merge_commit=source)
    view = integration.acceptance(env.config, env.store, "demo", registered.branch)
    assert view["incomplete"] == [record.id] and not view["tasks"]
    result = integration.accept(env.config, env.store, "demo", registered.branch, by="cli", partial=True)
    assert result["deleted_branches"] == [registered.branch] and wt.branch in result["warnings"][0]
    assert tip(wt.repo, wt.branch) == source and not env.store.load(record.id).meta["branch_deleted"]


def test_keep_accepted_branches(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, wt = ready
    env.config.project("demo").delete_branch_after_merge = False
    plan(env, {"id": record.id})
    merged = integration.merge_task(env.config, env.store, record.id)
    args = env.config, env.store, "demo", registered.branch
    result = integration.accept(*args, by="cli")
    assert result["deleted_branches"] == result["warnings"] == []
    assert tip(wt.repo, wt.branch) == merged.commit and tip(wt.repo, registered.branch) == merged.merge_commit
    assert not env.store.load(record.id).meta["branch_deleted"]
    before = integration.acceptance(*args)
    assert before["commits"][0]["sha"] == merged.merge_commit
    git(["branch", "-D", registered.branch], wt.repo)
    after = integration.acceptance(*args)
    for key in ("commits", "diffstat", "files_changed"):
        assert before[key] == after[key]


@pytest.mark.parametrize("problem", ["extra", "checkout", "protected"])
def test_keep_unsafe_task_branch(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                 milestone_merge: TaskRecord, problem: str) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    branch = milestone_merge.meta["branch"]
    if problem == "protected":
        project.protected_branches.append(branch)
    else:
        path = env.root / "extra-checkout"
        git(["worktree", "add", str(path), branch], project.repo)
        if problem == "extra":
            git(["commit", "--allow-empty", "-m", "unmerged work"], path)
            git(["worktree", "remove", str(path)], project.repo)
    original = tip(project.repo, branch)
    result = integration.accept(env.config, env.store, "demo", registered.branch, by="cli")
    assert result["deleted_branches"] == [registered.branch]
    assert branch in result["warnings"][0] and tip(project.repo, branch) == original
    assert not env.store.load(milestone_merge.id).meta["branch_deleted"]


def test_partial_acceptance(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                            milestone_merge: TaskRecord) -> None:
    env = pipeline_env
    plan(env, {"id": milestone_merge.id}, {"id": "Later"})
    args = env.config, env.store, "demo", registered.branch
    view = integration.acceptance(*args)
    assert view["plan_items"][-1]["state"] == "planned"
    assert view["incomplete"] == ["Later"] and not view["blocking"]
    with pytest.raises(IntegrationError, match="Later"):
        integration.accept(*args, by="cli")
    assert tip(env.config.project("demo").repo) == registered.base_commit
    unfinished = env.store.create(replace(parse_task(env.spec), id="Later"), "quick")
    unfinished.update(state="queued", base_branch=registered.branch)
    result = integration.accept(*args, by="cli", partial=True)
    assert result["deleted_branches"] == [milestone_merge.meta["branch"]]
    assert "Later" in result["warnings"][0] and registered.branch in result["warnings"][0]
    assert tip(env.config.project("demo").repo, registered.branch) == milestone_merge.meta["merge_commit"]
    assert integration.get(env.config, "demo", registered.branch).accepted["partial"]


def test_acceptance_conflict(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                             milestone_merge: TaskRecord) -> None:
    env = pipeline_env
    repo = env.config.project("demo").repo
    (repo / "answer.txt").write_bytes(b"base work\n")
    git(["commit", "-am", "conflicting base work"], repo)
    before = tip(repo)
    with pytest.raises(IntegrationError):
        integration.accept(env.config, env.store, "demo", registered.branch, by="cli")
    assert tip(repo) == before and not git(["status", "--porcelain"], repo)
    assert not git(["rev-parse", "--verify", "MERGE_HEAD"], repo, check=False)
    assert integration.get(env.config, "demo", registered.branch).state == "active"
    assert Path(registered.worktree).exists() and len(milestone_merge.events.read({"merge"})) == 1


def test_only_human_interfaces_call_accept() -> None:
    package = Path(integration.__file__).parent
    callers = set()
    for path in package.rglob("*.py"):
        module = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(module):
            qualified = isinstance(node, ast.Attribute) and ast.unparse(node) == "integration.accept"
            imported = (isinstance(node, ast.ImportFrom) and node.module == "orch.integration"
                        and any(alias.name == "accept" for alias in node.names))
            if qualified or imported:
                callers.add(path.relative_to(package).as_posix())
    assert callers == {"cli.py", "tui/app.py"}


@pytest.mark.parametrize("fail", [False, True])
def test_merged_dependencies(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                             ready: tuple[TaskRecord, Worktree], fail: bool) -> None:
    env = pipeline_env
    record, wt = ready
    configure_install(env)
    target = Path(registered.worktree)
    original = tip(target)
    project = env.config.project("demo")
    if fail:
        project.prepare[0].cmd = '{python} -c "raise SystemExit(2)"'
    record.update(accepted_prepare=prepare.digest(project.prepare, wt.path))
    result = integration.merge_task(env.config, env.store, record.id)
    assert Path(result.logs[0]).name == "verify.prepare.log"
    if fail:
        assert not result.ok and result.failure == "integration_verify_failed" and tip(target) == original
        assert record.events.read({"error"})[-1]["step"] == "prepare" and len(result.logs) == 1
    else:
        assert result.ok and result.verified
        assert (target / "installed.tmp").read_text(encoding="utf-8") == "fixed\n"
        assert Path(result.logs[1]).name == "verify.installed.log"


@pytest.mark.parametrize("case", [
    "added", "extended", "unchanged", "accepted", "digest_only", "reverted", "reconfigured",
])
def test_approved_prepare_inputs(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                 ready: tuple[TaskRecord, Worktree], case: str) -> None:
    env = pipeline_env
    record, wt = ready
    project = env.config.project("demo")
    args = env.config, env.store, record.id
    if case in {"accepted", "digest_only", "reverted", "reconfigured"}:
        configure_install(env)
        digest = prepare.digest(project.prepare, wt.path)
        record.update(accepted_prepare=digest)
        if case != "digest_only":
            record.update(accepted_prepare_blobs=prepare.normalized_inputs(project.prepare, wt, digest))
        if case == "reverted":
            git(["restore", "answer.txt"], wt.path)
            (wt.path / "demo.txt").write_bytes(b"other change")
    elif case == "extended":
        configure_install(env, "protected.txt")
    ops.approve(*args, by="cli")
    if case == "extended":
        project.prepare[0].inputs.append("answer.txt")
    elif case in {"unchanged", "reconfigured"}:
        configure_install(env, "protected.txt")
    elif case == "added":
        configure_install(env)
    target = Path(registered.worktree)
    result = integration.merge_task(*args)
    if case in {"added", "extended"}:
        assert result.failure == "dependency_merge" and not result.logs
        assert env.store.load(record.id).state == State.APPROVED and tip(target) == registered.base_commit
        assert not (target / "installed.tmp").exists()
        finding, = record.events.read({"error"})[-1]["findings"]
        assert finding["key"].startswith("dependency:") and "answer.txt" in finding["text"]
    else:
        assert result.ok and result.verified and (target / "installed.tmp").is_file()


@pytest.mark.parametrize("case", ["input", "forbidden", "different", "new_finding"])
def test_merge_rename_requires_permission_before_install(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                                        ready: tuple[TaskRecord, Worktree], case: str) -> None:
    env = pipeline_env
    record, wt = ready
    target = Path(registered.worktree)
    project = env.config.project("demo")
    configure_install(env, "demo.lock" if case != "forbidden" else "protected.txt")
    if case == "forbidden":
        project.forbidden_paths.append("demo.lock")
    if case == "different":
        project.prepare[0].inputs.append("demo.cfg")
    git(["mv", "answer.txt", "demo.lock"], target)
    git(["commit", "-m", "rename to demo.lock"], target)
    pre = tip(target)
    args = env.config, env.store, record.id
    result = integration.merge_task(*args, reuse=True)
    assert result.failure == ("audit_violation" if case == "forbidden" else "dependency_merge")
    assert not result.logs and tip(target) == pre and not (target / "installed.tmp").exists()
    assert env.store.load(record.id).state == State.AWAITING_HUMAN
    preview = ops.approval_preview(*args)
    assert len(preview.findings) == 1 and "demo.lock" in preview.findings[0].text
    approved = ops.approve(*args, by="cli", permits=preview.permits)
    if case == "different":
        (target / "demo.cfg").write_bytes(b"new")
        git(["add", "demo.cfg"], target)
        git(["commit", "-m", "another accepted input"], target)
    if case == "new_finding":
        project.forbidden_paths.append("demo.lock")
    pre = tip(target)
    retry = integration.merge_task(*args)
    if case in {"different", "new_finding"}:
        assert retry.failure == ("dependency_merge" if case == "different" else "audit_violation")
        assert not retry.logs and tip(target) == pre and not (target / "installed.tmp").exists()
        assert env.store.load(record.id).state == State.APPROVED
        error = record.events.read({"error"})[-1]
        assert any(item["key"] not in preview.permits for item in error["findings"])
    else:
        assert retry.ok and retry.verified and retry.commit == approved.commit
        assert (target / "installed.tmp").is_file()
        assert (target / "demo.lock").read_text(encoding="utf-8") == "fixed\n"


def test_conflict_cannot_hide_missing_audit(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                           ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, wt = ready
    record.update(round=1)
    (wt.path / "protected.txt").write_bytes(b"change")
    target = Path(registered.worktree)
    (target / "answer.txt").write_bytes(b"other")
    git(["commit", "-am", "other work"], target)
    pre = tip(target)
    result = integration.merge_task(env.config, env.store, record.id)
    assert result.failure == "audit_violation"
    assert tip(target) == pre and not git(["ls-files", "-u"], target)
    assert env.store.load(record.id).state == State.AWAITING_HUMAN
    args = env.config, env.store, record.id
    preview = ops.approval_preview(*args)
    assert [key.partition(":")[0] for key in preview.permits] == ["missing_audit", "path"]
    ops.approve(*args, by="cli", permits=preview.permits)
    git(["restore", "--source=HEAD^", "answer.txt"], target)
    git(["commit", "-am", "resolve conflicting change"], target)
    assert integration.merge_task(*args).ok


def test_preview_after_blocked_prepare_includes_paths(pipeline_env: PipelineEnv,
                                                      ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, wt = ready
    configure_install(env)
    (wt.path / "protected.txt").write_bytes(b"change")
    record.events.append("audit", round=record.round, violations=["Forbidden paths changed: protected.txt"])
    args = env.config, env.store, record.id
    assert integration.merge_task(*args).failure == "audit_violation"
    assert tip(wt.path) == wt.base_commit
    preview = ops.approval_preview(*args)
    assert [key.partition(":")[0] for key in preview.permits] == ["audit", "path"]
    (wt.path / "protected.txt").write_bytes(b"changed after preview")
    with pytest.raises(ops.OpsError, match="findings changed"):
        ops.approve(*args, by="cli", permits=preview.permits)
    assert env.store.load(record.id).state == State.AWAITING_HUMAN


def test_approved_violation_disables_reuse(pipeline_env: PipelineEnv, ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, _ = ready
    args = env.config, env.store, record.id
    env.config.project("demo").checks = [CheckSpec("unit", env.command)]
    record.events.append("audit", round=record.round, violations=["HEAD moved"])
    assert integration.merge_task(*args).failure == "audit_violation"
    preview = ops.approval_preview(*args)
    ops.approve(*args, by="cli", permits=preview.permits)
    with patch.object(integration, "_reuse", side_effect=AssertionError("unchecked task")):
        result = integration.merge_task(*args, reuse=True)
    assert result.ok and result.reused_from is None
    assert [event["name"] for event in record.events.read({"check"})] == ["unit"]


@pytest.mark.parametrize("needs_setup", [False, True])
def test_requested_check_runs_last(pipeline_env: PipelineEnv, ready: tuple[TaskRecord, Worktree],
                                   needs_setup: bool) -> None:
    env = pipeline_env
    record, _ = ready
    args = env.config, env.store, record.id
    set_acceptance(replace(env, spec=record.dir / "task.md"), ["check: setup"])
    setup = '''{python} -c "from pathlib import Path; Path('demo.tmp').touch()"'''
    unit = '''{python} -c "from pathlib import Path; assert Path('demo.tmp').exists()"'''
    env.config.project("demo").checks = [
        CheckSpec("setup", setup, run="requested"),
        CheckSpec("unit", unit if needs_setup else env.command),
    ]
    record.events.append("audit", round=record.round, violations=["HEAD moved"])
    ops.approve(*args, by="cli", permits=ops.approval_preview(*args).permits)
    result = integration.merge_task(*args)
    checks = [event["name"] for event in record.events.read({"check"})]
    if needs_setup:
        assert result.failure == "integration_verify_failed" and checks == ["unit"]
    else:
        assert result.ok and checks == ["unit", "setup"]


def test_rename_counts_both_paths(pipeline_env: PipelineEnv, ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, wt = ready
    env.config.project("demo").max_changed_files = 1
    git(["restore", "answer.txt"], wt.path)
    git(["mv", "answer.txt", "demo.txt"], wt.path)
    args = env.config, env.store, record.id
    assert integration.merge_task(*args).failure == "audit_violation"
    preview = ops.approval_preview(*args)
    assert len(preview.findings) == 2
    assert all("Changed 2 files" in item.text for item in preview.findings)
    ops.approve(*args, by="cli", permits=preview.permits)
    assert integration.merge_task(*args).ok


def test_accepted_changes_in_separate_entries(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                              ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, wt = ready
    configure_install(env)
    project = env.config.project("demo")
    project.prepare.append(replace(project.prepare[0], inputs=["demo.lock"], cmd='{python} -c "print(1)"'))
    record.update(accepted_prepare=prepare.digest(project.prepare, wt.path))
    target = Path(registered.worktree)
    (target / "demo.lock").write_bytes(b"accepted on integration")
    git(["add", "demo.lock"], target)
    git(["commit", "-m", "other entry"], target)
    assert integration.merge_task(env.config, env.store, record.id).ok
    assert (target / "installed.tmp").read_text(encoding="utf-8") == "fixed\n"


class Interrupted(BaseException):
    pass


@pytest.mark.parametrize("method", MERGE_METHODS)
@pytest.mark.parametrize("outcome", ["pass", "fail", "move", "head"])
def test_branch_during_check(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                             ready: tuple[TaskRecord, Worktree], method: str, outcome: str) -> None:
    env = pipeline_env
    record, wt = ready
    project = env.config.project("demo")
    project.merge_method = method
    command = env.command if outcome != "fail" else '{python} -c "raise SystemExit(1)"'
    project.checks = [CheckSpec("unit", command)]
    pre = registered.base_commit
    ref = f"refs/heads/{registered.branch}"
    target = Path(registered.worktree)
    other = git(["commit-tree", "HEAD^{tree}", "-p", pre, "-m", "other"], wt.repo).strip()
    run = integration.runner.run_check
    seen = []
    tree = commit_tree(wt, exclude=set(), exclude_globs=[])
    cache = env.config.server.data_dir, project.name, tree, project.checks, prepare.digest([], wt.path)
    verified.write(*cache, task=record.id, round=1, source="task")

    def observe(spec: CheckSpec, cwd: Path, log: Path, **kwargs: Any) -> CheckResult:
        seen.append((tip(wt.repo, ref), git(["branch", "--show-current"], cwd).strip(),
                     env.store.load(record.id).state, verified.find(*cache)))
        if outcome == "move":
            git(["update-ref", ref, other, pre], wt.repo)
        elif outcome == "fail":
            verified.write(*cache, task="other", round=2, source="task")
        result = run(spec, cwd, log, **kwargs)
        if outcome == "head":
            git(["switch", "--detach", other], cwd)
        return result

    with patch.object(integration.runner, "run_check", observe):
        if outcome in {"move", "head"}:
            with pytest.raises(IntegrationError, match="changed"):
                integration.merge_task(env.config, env.store, record.id)
        else:
            result = integration.merge_task(env.config, env.store, record.id)
            assert result.ok == (outcome == "pass")
    assert seen == [(pre, "", State.AWAITING_HUMAN, None)]
    assert git(["branch", "--show-current"], target).strip() == registered.branch
    if outcome == "fail":
        assert verified.find(*cache) is None
    if outcome != "pass":
        assert tip(target) == (other if outcome == "move" else pre)
        assert not record.events.read({"merge"})
    assert not integration.get(env.config, project, registered.branch).busy


def test_edited_worktree_during_publication(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                            ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, wt = ready
    args = env.config, env.store, record.id
    ops.approve(*args, by="cli")
    with patch.object(integration, "_finish_merge", side_effect=Interrupted), pytest.raises(Interrupted):
        integration.merge_task(*args)
    (wt.path / "answer.txt").write_bytes(b"later")
    (wt.path / "new.txt").write_bytes(b"new")
    integration.recover(env.config, env.store, "demo", registered.branch)
    final = env.store.load(record.id)
    assert final.state == State.MERGED and final.meta["worktree_removed"] is False
    assert (Path(registered.worktree) / "answer.txt").read_text(encoding="utf-8") == "fixed\n"
    assert (wt.path / "answer.txt").read_bytes() == b"later"
    assert (wt.path / "new.txt").read_bytes() == b"new"


@pytest.mark.parametrize("method", MERGE_METHODS)
@pytest.mark.parametrize("point", [
    "commit", "build", "check", "intent", "publish", "attach", "registry",
    "approved", "merged", "event", "cleanup", "report",
])
def test_resume_publication(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                            ready: tuple[TaskRecord, Worktree], method: str, point: str) -> None:
    env = pipeline_env
    record, wt = ready
    project = env.config.project("demo")
    project.merge_method = method
    target = Path(registered.worktree)
    if method == "rebase":
        git(["commit", "--allow-empty", "-m", "other"], target)
    pre = tip(target)
    if point == "check":
        project.checks = [CheckSpec("unit", env.command)]

    def after(fn: Any, when: Any = None) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            result = fn(*args, **kwargs)
            if when is None or when(*args, **kwargs):
                raise Interrupted
            return result
        return wrapped

    with pytest.MonkeyPatch.context() as mp:
        if point == "commit":
            mp.setattr(ops, "commit_all", after(ops.commit_all))
        elif point == "build":
            mp.setattr(integration, "merge_detached", after(integration.merge_detached))
        elif point == "check":
            mp.setattr(integration, "_run_checks", after(integration._run_checks))
        elif point == "intent":
            mp.setattr(TaskRecord, "update", after(TaskRecord.update, lambda r, **kw: kw.get("integrating")))
        elif point == "publish":
            mp.setattr(integration, "git", after(git, lambda args, *a, **kw: args[0] == "update-ref"))
        elif point == "attach":
            mp.setattr(integration, "_finish_merge", Mock(side_effect=Interrupted))
        elif point == "registry":
            mp.setattr(integration, "_save", after(integration._save, lambda p, b: b[registered.branch].merges))
        elif point in ("approved", "merged"):
            mp.setattr(TaskRecord, "update", after(TaskRecord.update, lambda r, **kw: kw.get("state") == point))
        elif point == "event":
            mp.setattr(EventLog, "append", after(EventLog.append, lambda log, kind, **kw: kind == "merge"))
        elif point == "cleanup":
            mp.setattr(ops, "_approval_cleanup", after(ops._approval_cleanup))
        else:
            mp.setattr(Path, "write_text", after(Path.write_text, lambda p, *a, **kw: p == record.dir / "report.md"))
        if point in {"commit", "build", "check", "intent", "publish"}:
            # A hard kill cannot run the checkout context's finally block.
            mp.setattr(integration._Checkout, "restore", lambda self: None)
        with pytest.raises(Interrupted):
            integration.merge_task(env.config, env.store, record.id)

    original = tip(wt.repo, wt.branch)
    published = tip(wt.repo, registered.branch)
    if point in {"commit", "build", "check", "intent"}:
        assert published == pre
    else:
        assert published != pre
    integration.recover(env.config, env.store, "demo", registered.branch)
    if env.store.load(record.id).state == State.AWAITING_HUMAN:
        integration.merge_task(env.config, env.store, record.id)
    integration.recover(env.config, env.store, "demo", registered.branch)
    final = env.store.load(record.id)
    assert final.state == State.MERGED and not final.meta.get("integrating")
    assert final.meta["commit"] == original == tip(wt.repo, wt.branch)
    assert final.meta["merge_commit"] == tip(target) != pre
    if published != pre:
        assert tip(target) == published
    assert git(["branch", "--show-current"], target).strip() == registered.branch
    assert [e["to"] for e in record.events.read({"state"})][-2:] == ["approved", "merged"]
    event, = record.events.read({"merge"})
    entry = integration.get(env.config, project, registered.branch)
    merge, = entry.merges
    assert not entry.busy and entry.checked["commit"] == tip(target) == merge["merge_commit"] == event["merge_commit"]
    assert not wt.path.exists() and (record.dir / "report.md").is_file()
    if point == "check":
        paths = [Path(e["log_path"]) for e in record.events.read({"check"})]
        assert len(set(paths)) == 2 and all(path.exists() for path in paths)


@pytest.mark.parametrize("method", ["rebase", "merge-commit", "squash"])
def test_restore_conflict(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                          ready: tuple[TaskRecord, Worktree], method: str) -> None:
    env = pipeline_env
    record, wt = ready
    target = Path(registered.worktree)
    (target / "answer.txt").write_bytes(b"other")
    git(["commit", "-am", "other"], target)
    pre = tip(target)
    env.config.project("demo").merge_method = method
    with patch.object(integration, "_fail", side_effect=Interrupted), patch.object(integration._Checkout, "restore"):
        with pytest.raises(Interrupted):
            integration.merge_task(env.config, env.store, record.id)
    assert git(["ls-files", "-u"], target)
    integration.recover(env.config, env.store, "demo", registered.branch)
    assert git(["branch", "--show-current"], target).strip() == registered.branch
    assert tip(target) == pre and not git(["status", "--porcelain"], target)
    assert tip(wt.path) == env.store.load(record.id).meta["commit"]


@pytest.mark.parametrize("survivor", [None, 123, 456])
def test_recover_process(pipeline_env: PipelineEnv, registered: IntegrationBranch, survivor: int | None) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    with integration._registry(env.config, project) as (path, branches):
        branches[registered.branch].busy = dict(children=[dict(pid=123, created=42)])
        integration._save(path, branches)
    process = Mock(pid=123)
    child = Mock(pid=456)
    process.create_time.return_value = 42
    process.children.return_value = [child]
    process.is_running.return_value = survivor == process.pid
    child.is_running.return_value = survivor == child.pid
    tree = [child, process]
    alive = [p for p in tree if p.pid == survivor]
    gone = [p for p in tree if p.pid != survivor]
    with patch.object(psutil, "Process", return_value=process), patch.object(
            psutil, "wait_procs", return_value=(gone, alive)) as wait:
        if survivor is not None:
            with pytest.raises(IntegrationError, match=str(survivor)):
                integration.recover(env.config, env.store, "demo", registered.branch)
        else:
            integration.recover(env.config, env.store, "demo", registered.branch)
        wait.assert_called_once_with(tree, timeout=5)
    entry = integration.get(env.config, project, registered.branch)
    assert entry and bool(entry.busy) == (survivor is not None)


def test_ambiguous_publication(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                               ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, wt = ready
    pre = registered.base_commit
    other = git(["commit-tree", "HEAD^{tree}", "-p", pre, "-m", "other"], wt.repo).strip()
    record.update(integrating=dict(branch=registered.branch, pre=pre, merge_commit=other))
    target = Path(registered.worktree)
    git(["commit", "--allow-empty", "-m", "moved"], target)
    with pytest.raises(IntegrationError) as error:
        integration.recover(env.config, env.store, "demo", registered.branch)
    assert all(value in str(error.value) for value in [record.id, pre, other, tip(target)])
    assert env.store.load(record.id).meta == record.meta


@pytest.mark.parametrize("busy", [False, True])
def test_block_partial_acceptance(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                  milestone_merge: TaskRecord, busy: bool) -> None:
    env = pipeline_env
    if busy:
        with integration._registry(env.config, env.config.project("demo")) as (path, branches):
            branches[registered.branch].busy = dict(children=[])
            integration._save(path, branches)
    else:
        milestone_merge.update(integrating=dict(branch=registered.branch))
    args = env.config, env.store, "demo", registered.branch
    assert any("resume the run" in reason for reason in integration.acceptance(*args)["blocking"])
    with pytest.raises(IntegrationError, match="resume the run"):
        integration.accept(*args, by="cli", partial=True)


def test_acceptance_rechecks_tip_and_key(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                         milestone_merge: TaskRecord) -> None:
    env = pipeline_env
    args = env.config, env.store, "demo", registered.branch
    project = env.config.project("demo")
    project.checks = [CheckSpec("unit", env.command)]
    view = integration.acceptance(*args)
    assert view["warning"] and view["ready"]
    target = Path(registered.worktree)
    git(["switch", "--detach", registered.base_commit], target)
    git(["branch", "-f", registered.branch, registered.base_commit], target)
    git(["switch", registered.branch], target)
    git(["commit", "--allow-empty", "-m", "other"], target)
    view = integration.acceptance(*args)
    assert not view["tasks"] and view["incomplete"] == [milestone_merge.id]
    assert view["warning"] and not view["ready"]
    result = integration.accept(*args, by="cli", partial=True)
    assert milestone_merge.meta["branch"] not in result["deleted_branches"]


@pytest.mark.parametrize("retry", ["merge_task", "approve"])
def test_retry_failed_commit_with_edits(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                        ready: tuple[TaskRecord, Worktree], retry: str) -> None:
    env = pipeline_env
    record, wt = ready
    with patch.object(ops, "commit_all", side_effect=WorktreeError("pre-commit failed")):
        with pytest.raises(IntegrationError, match="pre-commit failed"):
            integration.merge_task(env.config, env.store, record.id)
    failed = env.store.load(record.id)
    assert failed.state == State.AWAITING_HUMAN
    intent = failed.meta["committing"]
    assert intent["parent"] == tip(wt.path) == registered.base_commit
    (wt.path / "answer.txt").write_bytes(b"reformatted")

    if retry == "merge_task":
        assert integration.merge_task(env.config, env.store, record.id).ok
        assert git(["show", f"{registered.branch}:answer.txt"], wt.repo) == "reformatted"
    else:
        argv = ["--config", str(env.config.path), "approve", record.id, "--yes"]
        assert cli.main(argv) == 2
        assert env.store.load(record.id).state == State.AWAITING_HUMAN
        allow_yes(env)
        assert cli.main(argv) == 0
        assert tip(wt.repo, registered.branch) == registered.base_commit
    final = env.store.load(record.id)
    assert final.state == (State.MERGED if retry == "merge_task" else State.APPROVED)
    assert not final.meta.get("committing")
    commit = final.meta["commit"]
    assert tip(wt.repo, f"{commit}^") == intent["parent"]
    assert tip(wt.repo, f"{commit}^{{tree}}") != intent["tree"]
    assert git(["show", f"{commit}:answer.txt"], wt.repo) == "reformatted"


def test_interrupted_commit_rejects_unexpected_tip(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                                    ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, wt = ready
    with patch.object(ops, "commit_all", side_effect=Interrupted):
        with pytest.raises(Interrupted):
            integration.merge_task(env.config, env.store, record.id)
    intent = env.store.load(record.id).meta["committing"]
    assert intent["parent"] == tip(wt.path)
    git(["commit", "--allow-empty", "-m", "other"], wt.path)
    other = tip(wt.path)
    with pytest.raises(IntegrationError, match="unexpected task tip"):
        integration.merge_task(env.config, env.store, record.id)
    assert tip(wt.path) == other and tip(wt.repo, registered.branch) == registered.base_commit
    assert not env.store.load(record.id).meta.get("commit")


@pytest.mark.parametrize("action", ["approve", "merge"])
def test_retried_squash_in_integration_branch(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                               ready: tuple[TaskRecord, Worktree], action: str) -> None:
    env = pipeline_env
    record, wt = ready
    plan(env, {"id": record.id})
    project = env.config.project("demo")
    project.merge_method = "squash"
    target = Path(registered.worktree)
    # Different parents guarantee distinct task and squash commits.
    git(["commit", "--allow-empty", "-m", "advance integration"], target)
    args = env.config, env.store, record.id
    if action == "merge":
        ops.approve(*args, by="cli")

    def publish() -> None:
        if action == "approve":
            ops.approve(*args, by="cli", merge=True)
        else:
            ops.merge(*args, by="cli")

    with patch.object(TaskRecord, "transition", side_effect=Interrupted):
        with pytest.raises(Interrupted):
            publish()
    squash = tip(target)
    assert env.store.load(record.id).meta["merge_commit"] == squash
    assert not ops._ancestor(wt.repo, tip(wt.repo, wt.branch), squash)
    publish()
    merged = env.store.load(record.id)
    assert merged.state == State.MERGED and merged.meta["merge_skipped"] == "already merged"
    assert integration.merged_commit(project, merged) == squash == tip(target)
    assert integration.contained(project, merged, squash)
    assert ops.check_branch_deletion(project, merged)
    view = integration.acceptance(env.config, env.store, "demo", registered.branch)
    assert view["ready"] and not view["incomplete"]
    task, = view["tasks"]
    assert task["task"] == record.id and task["merge_commit"] == squash and task["method"] == "squash"
    result = integration.accept(env.config, env.store, "demo", registered.branch, by="cli")
    assert wt.branch in result["deleted_branches"] and not result["warnings"]
    assert not git(["branch", "--list", wt.branch], wt.repo)


def test_skipped_squash_after_removing_later_work(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                                    ready: tuple[TaskRecord, Worktree]) -> None:
    env = pipeline_env
    record, wt = ready
    plan(env, {"id": record.id})
    project = env.config.project("demo")
    target = Path(registered.worktree)
    ops.approve(env.config, env.store, record.id, by="cli")
    git(["merge", "--ff-only", wt.branch], target)
    git(["commit", "--allow-empty", "-m", "later work"], target)
    ops.merge(env.config, env.store, record.id, method="squash", by="cli")
    merged = env.store.load(record.id)
    assert merged.meta["merge_skipped"] == "already merged"
    assert merged.meta["merge_commit"] == tip(target) != merged.meta["commit"]

    # Keep the task and drop only the later commit present when the merge was skipped.
    git(["switch", "--detach"], target)
    git(["branch", "-f", registered.branch, wt.branch], target)
    git(["switch", registered.branch], target)
    assert integration.merged_commit(project, merged) == tip(target) == merged.meta["commit"]
    assert ops.check_branch_deletion(project, merged)
    result = integration.accept(env.config, env.store, "demo", registered.branch, by="cli")
    assert wt.branch in result["deleted_branches"] and not result["warnings"]


def test_task_inherited_from_base(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                  milestone_merge: TaskRecord) -> None:
    env = pipeline_env
    record = env.store.create(replace(parse_task(env.spec), id="A"), "quick")
    record.update(state="merged", base_branch="main", commit=registered.base_commit, merged_via="detected",
                  merge_commit="a" * 40)
    plan(env, {"id": record.id}, {"id": milestone_merge.id})
    view = integration.acceptance(env.config, env.store, "demo", registered.branch)
    assert view["ready"] and [task["task"] for task in view["tasks"]] == [milestone_merge.id]


@pytest.mark.parametrize("stray", [False, True])
def test_interrupted_prepare_on_candidate(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                          ready: tuple[TaskRecord, Worktree], stray: bool) -> None:
    env = pipeline_env
    record, wt = ready
    project = env.config.project("demo")
    project.prepare = [PrepareSpec('{python} -c "print(1)"')]
    target = Path(registered.worktree)
    (wt.path / "candidate.txt").write_bytes(b"tracked only on candidate")
    pending = prepare.interruption_path(target)
    extra = target / "demo.txt"

    def interrupt(*args: Any, **kwargs: Any) -> None:
        assert pending.exists() and not git(["branch", "--show-current"], target)
        (target / "candidate.txt").write_bytes(b"installer edit")
        (target / "answer.txt").write_bytes(b"installer edit")
        if stray:
            extra.write_bytes(b"stray")
            git(["add", "demo.txt"], target)
            git(["commit", "-m", "demo"], target)
            (target / "toy.txt").write_bytes(b"untracked")
        raise Interrupted

    with patch.object(integration.runner, "run_check", interrupt), patch.object(integration._Checkout, "restore"):
        with pytest.raises(Interrupted):
            integration.merge_task(env.config, env.store, record.id)
    assert pending.exists()
    project.prepare = []
    if stray:
        # The switch discards the installer commit. Only the untracked file remains.
        with pytest.raises(IntegrationError, match="toy.txt") as problem:
            integration.recover(env.config, env.store, "demo", registered.branch)
        assert "candidate.txt" not in str(problem.value) and not extra.exists()
        assert not integration.get(env.config, project, registered.branch).busy
        (target / "toy.txt").write_bytes(b"still here")
        answer = target / "answer.txt"
        original = answer.read_bytes()
        answer.write_bytes(b"later edit")
        with pytest.raises(IntegrationError, match="toy.txt"):
            integration.verify_baseline(env.config, "demo", registered.branch, env.root, abort=threading.Event())
        assert answer.read_bytes() == b"later edit"
        answer.write_bytes(original)
        (target / "toy.txt").unlink()
    integration.recover(env.config, env.store, "demo", registered.branch)
    assert not pending.exists()
    assert git(["branch", "--show-current"], target).strip() == registered.branch
    assert tip(target) == registered.base_commit and not git(["status", "--porcelain"], target)
    assert not integration.get(env.config, project, registered.branch).busy


def test_out_of_scope_issue_at_acceptance(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                          milestone_merge: TaskRecord, capsys: pytest.CaptureFixture[str]) -> None:
    env, recipient = pipeline_env, milestone_merge
    for name in ("A", "B", "C"):
        record = env.store.create(replace(recipient.spec(), id=name, source=None,
                                          milestone="M2" if name == "C" else "M1"), "quick")
        record.update(state="merged")
        record.events.append("review", verdict="pass", open_issues=[
            {"for": recipient.id, "text": "Check parser."}, *[{"text": f"Note {n}"} for n in range(10)]])
    recipient.events.append("pack", role="worker", carried=[
        {"from": "A", "for": recipient.id, "text": "Check parser.", "id": "A#1", "hash": "476629003b1ff3fc"}])
    recipient.events.append("review", verdict="pass", by="planner", carried=[
        dict(id="A#1", hash="476629003b1ff3fc", status="open", reason="Out of scope")])
    view = integration.acceptance(env.config, env.store, "demo", registered.branch)
    assert view["ready"] and view["open_issue_count"] == 22 and len(view["open_issues"]) == 20
    rows = {row["id"]: row for row in view["open_issues"]}
    assert rows["A#1"]["delivery"] is None
    assert rows["B#1"]["delivery"] == f"arrived too late for {recipient.id}"
    assert "C#1" not in rows
    cli._print_acceptance(view)
    output = capsys.readouterr().out
    assert "Open issues: 22" in output and "A#1" in output and "Check parser." in output
    integration.accept(env.config, env.store, "demo", registered.branch, by="cli")
    accepted = integration.acceptance(env.config, env.store, "demo", registered.branch)
    assert accepted["open_issues"] == view["open_issues"]


@pytest.mark.parametrize("problem", ["missing", "malformed", "log"])
def test_unreadable_issue_source_does_not_block_acceptance(
    pipeline_env: PipelineEnv, registered: IntegrationBranch, milestone_merge: TaskRecord,
    monkeypatch: pytest.MonkeyPatch, problem: str,
) -> None:
    env = pipeline_env
    milestone_merge.events.append("review", verdict="pass", open_issues=[{"text": "Check parser."}])
    other = env.store.create(replace(milestone_merge.spec(), id="Other", source=None, milestone="M2"), "quick")
    other.update(state="merged")
    other.events.append("review", verdict="pass", open_issues=[{"text": "Other note."}])
    if problem == "missing":
        (other.dir / "task.md").unlink()
    elif problem == "malformed":
        (other.dir / "task.md").write_text("Invalid description", encoding="utf-8")
    else:
        read = EventLog.read

        def read_log(log: EventLog, types: set[str] | None = None) -> list[dict]:
            if log.path == other.events.path:
                raise OSError("Cannot read unrelated log")
            return read(log, types)

        monkeypatch.setattr(EventLog, "read", read_log)
        monkeypatch.setattr(integration, "_checked", lambda *args: False)

    args = (env.config, env.store, "demo", registered.branch)
    view = integration.acceptance(*args)
    assert view["ready"] and not view["blocking"]
    assert view["open_issue_count"] == 1
    assert view["open_issues"][0]["id"] == f"{milestone_merge.id}#1"
    assert "Other" in view["warning"] and "may be incomplete" in view["warning"]
    if problem == "log":
        assert "Cannot read unrelated log" in view["warning"] and "has not been verified" in view["warning"]
    else:
        assert "task.md" in view["warning"]
    assert integration.accept(*args, by="cli")["merge_commit"]


def test_home_merge_and_autopilot_require_approval(pipeline_env: PipelineEnv, ready: tuple[TaskRecord, Worktree],
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    from orch import onboarding

    env = pipeline_env
    record, wt = ready
    monkeypatch.setenv("ORCH_HOME", str(env.root))
    project = env.config.project("demo")
    onboarding.record_approval(env.config, project)
    original = tip(project.repo, record.meta["base_branch"])
    project.build = BuildSpec("demo")
    with patch.object(integration, "_checkout") as checkout:
        with pytest.raises(onboarding.CommandsNotApproved, match="build"):
            integration.merge_task(env.config, env.store, record.id, reuse=True)
        checkout.assert_not_called()
    assert tip(project.repo, record.meta["base_branch"]) == original and wt.path.is_dir()
    for mode in ("start", "resume", "handoff"):
        with pytest.raises(onboarding.CommandsNotApproved, match="build"):
            autopilot.run(env.config, "demo", "M1", mode=mode)
