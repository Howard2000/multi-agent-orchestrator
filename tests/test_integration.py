from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
from typing import Any

import pytest

from orch import integration
from orch.config import BuildSpec, MERGE_METHODS, TestSpec as CheckSpec
from orch.integration import IntegrationBranch, IntegrationError
from orch.locks import FileLock
from orch.runner import TestResult as CheckResult
from orch.states import State
from orch.store import TaskRecord
from orch.taskspec import parse_task
from orch.worktree import Worktree, create_worktree, git
from test_pipeline import PipelineEnv, pipeline_env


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
    record.events.append("review", verdict="pass")
    return record, wt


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
    project.tests = [CheckSpec("unit", env.command), CheckSpec("smoke", env.command)]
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
    assert record.meta["branch_deleted"] and not git(["branch", "--list", wt.branch], wt.repo)
    assert not record.events.read({"human"})
    merged, = record.events.read({"merge"})
    assert (merged["by"], merged["source"], merged["base"], merged["method"]) == (
        "planner", "integration", registered.branch, method)
    assert (merged["commit"], merged["merge_commit"], merged["verified"]) == (
        result.commit, result.merge_commit, True)
    assert integration.get(env.config, "demo", registered.branch).merges == [
        dict(task=record.id, commit=result.commit, merge_commit=result.merge_commit, verified=True, ts=merged["ts"])
    ]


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


@pytest.mark.parametrize("step", ["build", "unit"])
def test_verify_failed(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                       ready: tuple[TaskRecord, Worktree], step: str) -> None:
    env = pipeline_env
    record, wt = ready
    project = env.config.project("demo")
    fail = '{python} -c "raise SystemExit(1)"'
    project.build = BuildSpec(fail if step == "build" else env.command)
    project.tests = [CheckSpec("unit", fail)]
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
    assert not record.events.read({"human", "merge"}) and not record.meta["merged"]
    assert tip(wt.path) == result.commit
    assert integration.get(env.config, "demo", registered.branch).merges == []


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
    approve = integration.ops._approve_locked

    def revoke_after_approval(*args: Any, **kwargs: Any) -> integration.ops.Approved:
        approval = approve(*args, **kwargs)
        env.config.project("demo").protected_branches.append(registered.branch)
        return approval

    monkeypatch.setattr(integration.ops, "_approve_locked", revoke_after_approval)
    with pytest.raises(IntegrationError, match="protected"):
        integration.merge_task(env.config, env.store, record.id)
    assert tip(wt.repo) == tip(Path(registered.worktree)) == registered.base_commit
    assert not record.events.read({"human", "merge"})


def test_rollback_rechecks_checkout(pipeline_env: PipelineEnv, registered: IntegrationBranch,
                                    ready: tuple[TaskRecord, Worktree], monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    record, wt = ready
    project = env.config.project("demo")
    project.tests = [CheckSpec("unit", '{python} -c "raise SystemExit(1)"')]
    run_test = integration.runner.run_test

    def switch_checkout(test: CheckSpec, target: Path, log: Path) -> CheckResult:
        lock_path = env.config.server.data_dir / "integration" / "demo.dev-m1.lock"
        with FileLock(lock_path, timeout=0) as competing:
            assert not competing.acquired
        git(["switch", "-c", "release/other"], target)
        return run_test(test, target, log)

    monkeypatch.setattr(integration.runner, "run_test", switch_checkout)
    result = integration.merge_task(env.config, env.store, record.id)
    assert not result.ok and result.failure == "integration_verify_failed"
    assert result.merge_commit != registered.base_commit
    assert tip(wt.repo, "refs/heads/release/other") == result.merge_commit
    assert tip(wt.repo, "refs/heads/main") == registered.base_commit
    assert "could not roll back" in record.events.read({"error"})[-1]["message"]
    assert env.store.load(record.id).state == State.FAILED


def test_no_cli_or_web_entry_point() -> None:
    package = Path(integration.__file__).parent
    for source in [package / "cli.py", *(package / "web").rglob("*.py")]:
        assert "merge_task" not in source.read_text(encoding="utf-8-sig")
