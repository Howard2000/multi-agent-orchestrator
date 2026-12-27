import io
from pathlib import Path
from unittest.mock import Mock

import pytest

from orch import cli, ops
from orch.config import MERGE_METHODS
from orch.states import State
from orch.store import StoreError
from orch.worktree import git
from test_approve import integration_ready, invoke, pipeline_env, ready


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("method", MERGE_METHODS)
def test_merge(ready: tuple, method: str, linked: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    env, record, wt = ready
    project = env.config.project("demo")
    target = wt.repo
    if linked:
        git(["switch", "-c", "p2"], wt.repo)
        target = wt.repo.parent / "base-checkout"
        git(["worktree", "add", str(target), "main"], wt.repo)
    ops.approve(env.config, env.store, record.id, by="cli")
    project.base_branch = "p2"  # approval fixed the target to main
    project.merge_method = method
    if method != "ff-only":
        git(["commit", "--allow-empty", "-m", "base advanced"], target)
    parent = git(["rev-parse", "HEAD"], target).strip()
    preview = ops.merge_preview(env.config, env.store, record.id)
    assert (preview.merge_method, preview.current_branch, preview.base_branch) == (method, "main", "main")
    assert Path(preview.merge_dir) == target and preview.merge_ready and preview.not_ready_reason is None
    assert "answer.txt" in preview.diffstat and "validation.txt" not in preview.diffstat
    rebase = Mock(wraps=ops.rebase_task)
    monkeypatch.setattr(ops, "rebase_task", rebase)
    result = ops.merge(env.config, env.store, record.id, by="tui")
    record = env.store.load(record.id)
    assert record.state == State.MERGED and record.meta["merged"] is True
    assert record.meta["merged_via"] == method
    assert Path(result.merge_dir) == target and (target / "answer.txt").read_bytes() == b"approved\n"
    assert result.merge_commit == record.meta["merge_commit"] == git(["rev-parse", "HEAD"], target).strip()
    parents = git(["show", "-s", "--format=%P", "HEAD"], target).split()
    assert parents == ([parent, record.meta["commit"]] if method == "merge-commit" else [parent])
    if method == "rebase":
        temporary = project.worktree_root / f"{record.id}.rebase"
        assert rebase.call_args.args[0].path == temporary
        assert not temporary.exists() and temporary.name not in git(["worktree", "list"], wt.repo)
    event, = record.events.read({"merge"})
    assert (event["source"], event["method"], event["by"]) == ("merge", method, "tui")
    assert (event["commit"], event["base"], Path(event["merge_dir"])) == (result.merge_commit, "main", target)
    assert record.events.read({"human"})[-1]["action"] == "merge"
    if linked:
        assert git(["rev-parse", "HEAD"], wt.repo).strip() == wt.base_commit
    with pytest.raises(ops.OpsError, match="cannot merge state merged"):
        ops.merge(env.config, env.store, record.id, by="tui")
    assert len(record.events.read({"merge"})) == 1


@pytest.mark.parametrize("keep", [False, True])
@pytest.mark.parametrize("edited", [False, True])
def test_merge_retained_worktree(integration_ready: tuple, keep: bool, edited: bool) -> None:
    env, record, wt = integration_ready
    args = env.config, env.store, record.id
    ops.approve(*args, by="cli", keep_worktree=keep)
    # The fixture already has validation output and an artifact.
    (wt.path / ".orch-tmp").mkdir(exist_ok=True)
    (wt.path / ".orch-tmp/demo").write_bytes(b"temporary")
    if edited:
        (wt.path / "answer.txt").write_bytes(b"later")
        (wt.path / "new.txt").write_bytes(b"new")
    result = ops.merge(*args, by="cli")
    assert (Path(result.merge_dir) / "answer.txt").read_bytes() == b"approved\n"
    assert not (Path(result.merge_dir) / "new.txt").exists()
    assert wt.path.exists() == (keep or edited)
    if edited:
        assert (wt.path / "answer.txt").read_bytes() == b"later"
        assert (wt.path / "new.txt").read_bytes() == b"new"
        if not keep:
            assert record.events.read({"error"})[-1]["reason"] == "worktree_kept"


def test_rebase_conflict(ready: tuple) -> None:
    env, record, wt = ready
    approval = ops.approve(env.config, env.store, record.id, by="cli")
    (wt.repo / "answer.txt").write_bytes(b"conflict\n")
    git(["commit", "-am", "base change"], wt.repo)
    before = git(["rev-parse", "HEAD"], wt.repo)
    with pytest.raises(StoreError, match="answer.txt"):
        ops.merge(env.config, env.store, record.id, method="rebase", by="cli")
    assert env.store.load(record.id).state == State.APPROVED
    assert git(["rev-parse", "HEAD"], wt.repo) == before
    assert git(["rev-parse", wt.branch], wt.repo).strip() == approval.commit
    assert not git(["status", "--porcelain"], wt.repo)
    assert not (wt.path.parent / f"{record.id}.rebase").exists()
    assert ".rebase" not in git(["worktree", "list"], wt.repo)
    assert record.events.read({"error"})[-1]["reason"] == "merge_failed"
    assert not record.events.read({"merge"})


def test_preserve_approved_branch(ready: tuple) -> None:
    env, record, wt = ready
    ops.approve(env.config, env.store, record.id, by="cli", keep_worktree=True)
    assert invoke(env, "clean", record.id) == 0
    assert not wt.path.exists() and git(["rev-parse", wt.branch], wt.repo)
    git(["switch", wt.branch], wt.repo)
    git(["commit", "--allow-empty", "-m", "unreviewed"], wt.repo)
    git(["switch", "main"], wt.repo)
    with pytest.raises(StoreError, match="differs from the approved commit"):
        ops.merge(env.config, env.store, record.id, by="cli")
    assert env.store.load(record.id).state == State.APPROVED
    assert git(["rev-parse", "HEAD"], wt.repo).strip() == wt.base_commit


def test_mark_approved_merged(ready: tuple) -> None:
    env, record, wt = ready
    ops.approve(env.config, env.store, record.id, by="cli")
    git(["merge", "--no-ff", "--no-edit", wt.branch], wt.repo)
    assert invoke(env, "approve", record.id, "--mark-merged", "--yes") == 0
    record = env.store.load(record.id)
    assert record.state == State.MERGED and record.meta["merged_via"] == "manual"
    event, = record.events.read({"merge"})
    assert (event["source"], event["method"], event["by"]) == ("manual", "manual", "cli")
    assert event["commit"] == git(["rev-parse", "HEAD"], wt.repo).strip()


@pytest.mark.parametrize("problem", ["wrong_branch", "dirty", "missing_checkout"])
def test_readiness(ready: tuple, problem: str) -> None:
    env, record, wt = ready
    if problem == "dirty":
        (wt.repo / "answer.txt").write_bytes(b"base edit\n")
        reason = "has uncommitted tracked changes"
    else:
        git(["switch", "-c", "p2"], wt.repo)
        reason = "is on branch p2"
        if problem == "missing_checkout":
            target = wt.repo.parent / "base-target"
            git(["worktree", "add", str(target), "main"], wt.repo)
            target.rename(target.with_name("moved"))
            reason = "worktree prune"
    preview = ops.approval_preview(env.config, env.store, record.id)
    assert not preview.merge_ready and reason in preview.not_ready_reason
    ops.approve(env.config, env.store, record.id, by="cli", keep_worktree=True)
    separate = ops.merge_preview(env.config, env.store, record.id)
    assert not separate.merge_ready and separate.not_ready_reason == preview.not_ready_reason
    assert invoke(env, "merge", record.id, "--yes") == 2
    assert env.store.load(record.id).state == State.APPROVED
    assert record.events.read({"error"})[-1]["reason"] == "merge_failed"


def test_merge_yes_requires_opt_in(ready: tuple, monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]) -> None:
    env, record, _ = ready
    ops.approve(env.config, env.store, record.id, by="cli")
    monkeypatch.setattr(cli, "load_config", lambda path: env.config)
    env.config.approvals.allow_yes = False
    assert invoke(env, "merge", record.id, "--yes") == 2
    assert "approvals.allow_yes" in capsys.readouterr().err
    assert env.store.load(record.id).state == State.APPROVED
    env.config.approvals.allow_yes = True
    assert invoke(env, "merge", record.id, "--yes") == 0


def test_merge_cli_confirmation(ready: tuple, monkeypatch: pytest.MonkeyPatch,
                                capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    ops.approve(env.config, env.store, record.id, by="cli")
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(""))
    assert invoke(env, "merge", record.id) == 2
    assert "--yes" in capsys.readouterr().err
    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)
    monkeypatch.setattr("builtins.input", lambda prompt: record.id.lower())
    assert invoke(env, "merge", record.id) == 2
    assert env.store.load(record.id).state == State.APPROVED
    assert "answer.txt" in capsys.readouterr().out
    monkeypatch.setattr("builtins.input", lambda prompt: record.id)
    assert invoke(env, "merge", record.id, "--method", "squash") == 0
    assert str(wt.repo) in capsys.readouterr().out
    assert env.store.load(record.id).meta["merged_via"] == "squash"


def test_merge_refuses_integrating(ready: tuple) -> None:
    env, record, wt = ready
    record.update(state="approved", integrating={"branch": "dev/demo"})
    with pytest.raises(ops.OpsError, match="resume the run"):
        ops.merge(env.config, env.store, record.id, by="cli")
    assert wt.path.exists() and env.store.load(record.id).meta == record.meta
