import io
import os
from pathlib import Path

import pytest

from orch import claude_hook, cli, integration, ops, pipeline
from orch.pipeline import drive_task
from orch.states import State
from orch.store import StoreError, TaskRecord
from orch.taskspec import parse_task
from orch.workers import WorkerTurn
from orch.worktree import (
    Worktree, WorktreeError, commit_all, create_worktree, git, merge_into_base, remove_worktree,
)
from test_pipeline import PipelineEnv, configure_install, pipeline_env


def allow_yes(env: PipelineEnv) -> None:
    env.config.approvals.allow_yes = True
    with env.config.path.open("a", encoding="utf-8") as output:
        output.write("\napprovals: {allow_yes: true}\n")


@pytest.mark.parametrize("flags", [[], ["--merge"], ["--mark-merged"], ["--dependencies"]])
def test_yes_requires_opt_in(pipeline_env: PipelineEnv, flags: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert invoke(pipeline_env, "approve", "T1", "--yes", *flags) == 2
    assert "approvals.allow_yes: true" in capsys.readouterr().err


@pytest.fixture
def ready(pipeline_env: PipelineEnv) -> tuple[PipelineEnv, TaskRecord, Worktree]:
    env = pipeline_env
    allow_yes(env)
    project = env.config.project("demo")
    wt = create_worktree(project.repo, project.worktree_root, "T1", "main")
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state="awaiting_human", repo=str(wt.repo), worktree=str(wt.path),
                  branch=wt.branch, base_commit=wt.base_commit,
                  validation_outputs=["validation.txt"], artifact_paths=["**/*.obj"])
    (wt.path / "answer.txt").write_bytes(b"approved\n")
    (wt.path / "validation.txt").write_bytes(b"validation\n")
    (wt.path / "output.obj").write_bytes(b"artifact\n")
    return env, record, wt


def invoke(env: PipelineEnv, *args: str) -> int:
    return cli.main(["--config", str(env.config.path), *args])


@pytest.mark.parametrize("keep", [False, True])
def test_approve(ready: tuple, keep: bool, capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    flags = ["--keep-worktree"] if keep else []
    assert invoke(env, "approve", record.id, "--yes", "--message", "Human approval", *flags) == 0
    record = env.store.load(record.id)
    assert record.state == State.APPROVED
    sha = record.meta["commit"]
    assert git(["rev-parse", wt.branch], wt.repo).strip() == sha
    assert git(["show", "-s", "--format=%s", sha], wt.repo).strip() == "Human approval"
    patch = Path(record.meta["patch"])
    git(["apply", "--check", str(patch)], wt.repo)
    assert b"validation.txt" not in patch.read_bytes() and b"output.obj" not in patch.read_bytes()
    assert wt.path.exists() == keep
    assert record.meta.get("worktree_removed", False) == (not keep)
    assert record.events.read({"human"})[-1]["merged"] is False
    assert record.events.read({"state"})[-1]["commit"] == sha
    assert "State: approved" in (record.dir / "report.md").read_text(encoding="utf-8")
    out = capsys.readouterr().out
    # The hint names the checkout that has the base branch (it may be another git worktree).
    assert "Run: orch merge T1" in out and str(wt.repo) in out


@pytest.fixture
def integration_ready(ready: tuple[PipelineEnv, TaskRecord, Worktree]) -> tuple[PipelineEnv, TaskRecord, Worktree]:
    env, record, _ = ready
    entry = integration.create(env.config, "demo", "M1", by="cli")
    record.update(base_branch=entry.branch)
    record.events.append("audit", round=record.round, violations=[])
    return ready


def test_second_approval_keeps_worktree(integration_ready: tuple[PipelineEnv, TaskRecord, Worktree]) -> None:
    env, record, wt = integration_ready
    args = env.config, env.store, record.id
    ops.approve(*args, by="cli")
    assert env.store.load(record.id).meta["kept_for_integration"]
    record.update(state="awaiting_human")
    ops.approve(*args, by="cli", keep_worktree=True)
    assert not env.store.load(record.id).meta["kept_for_integration"]
    assert integration.merge_task(*args).ok and wt.path.is_dir()


def test_only_previewed_findings_are_permitted(ready: tuple[PipelineEnv, TaskRecord, Worktree]) -> None:
    env, record, wt = ready
    args = env.config, env.store, record.id
    record.events.append("audit", round=record.round, violations=["Forbidden paths changed: protected.txt"])
    record.events.append("audit", round=record.round, check="sandbox_preflight", ok=True)
    first = ops.approval_preview(*args)
    assert [item.text for item in first.findings] == ["Forbidden paths changed: protected.txt"]
    record.events.append("error", round=record.round, reason="audit_violation",
                         findings=[dict(key="new", text="new finding")])
    for permits in (None, first.permits):
        with pytest.raises(ops.OpsError, match="preview"):
            ops.approve(*args, by="cli", permits=permits)
    assert env.store.load(record.id).state == State.AWAITING_HUMAN
    assert git(["rev-parse", "HEAD"], wt.path).strip() == wt.base_commit
    current = ops.approval_preview(*args)
    assert current.findings == [ops.Finding("new", "new finding")]
    ops.approve(*args, by="cli", permits=current.permits)
    assert record.events.read({"human"})[-1]["permits"] == ["new"]


def test_confirmation_and_state(ready: tuple, monkeypatch: pytest.MonkeyPatch,
                                capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("T1\n"))
    assert invoke(env, "approve", "T1") == 2
    assert "--yes" in capsys.readouterr().err
    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "wrong")
    assert invoke(env, "approve", "T1") == 2
    output = capsys.readouterr()
    assert "not approved" in output.err
    assert "answer.txt" in output.out and "output.obj" not in output.out
    assert "validation.txt" not in output.out
    monkeypatch.setattr("builtins.input", lambda prompt: "T1")
    assert invoke(env, "approve", "T1") == 0
    assert invoke(env, "approve", "T1", "--yes") == 2
    assert "cannot approve state approved" in capsys.readouterr().err


@pytest.mark.parametrize("keep", [False, True])
def test_merge_success(ready: tuple, keep: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    env, record, wt = ready
    if keep:
        env.config.project("demo").delete_branch_after_merge = False
        monkeypatch.setattr(cli, "load_config", lambda path: env.config)
    (wt.repo / "untracked.txt").write_bytes(b"keep me")
    assert invoke(env, "approve", "T1", "--yes", "--merge") == 0
    meta = env.store.load("T1").meta
    assert meta["merge_commit"] == git(["rev-parse", "HEAD"], wt.repo).strip()
    event, = record.events.read({"merge"})
    assert (event["source"], event["method"], event["by"]) == ("approve", "merge-commit", "cli")
    assert (event["commit"], event["base"], Path(event["merge_dir"])) == (meta["merge_commit"], "main", wt.repo)
    assert git(["rev-parse", "HEAD^2"], wt.repo).strip() == meta["commit"]
    assert (wt.repo / "untracked.txt").read_bytes() == b"keep me"
    assert meta["branch_deleted"] is not keep
    assert bool(git(["branch", "--list", wt.branch], wt.repo)) == keep
    assert invoke(env, "clean", "T1", "--delete-branch") == 0
    assert not git(["branch", "--list", wt.branch], wt.repo)


@pytest.mark.parametrize("pending", [False, True])
def test_approve_clean_worker_tip(ready: tuple[PipelineEnv, TaskRecord, Worktree], pending: bool) -> None:
    env, record, wt = ready
    git(["commit", "-am", "worker edit"], wt.path)
    tip = git(["rev-parse", "HEAD"], wt.path).strip()
    (wt.path / ".orch-tmp").mkdir(exist_ok=True)
    (wt.path / ".orch-tmp/worker.tmp").write_bytes(b"temp")
    git(["add", "output.obj"], wt.path)
    if pending:
        record.update(committing=dict(parent=tip, tree=git(["rev-parse", "HEAD^{tree}"], wt.path).strip()))
    record.events.append("audit", round=record.round, violations=[f"HEAD moved from {wt.base_commit} to {tip}"])
    args = env.config, env.store, record.id
    preview = ops.approval_preview(*args)
    result = ops.approve(*args, by="cli", permits=preview.permits)
    assert result.commit == tip and "commit" in result.skipped
    assert not env.store.load(record.id).meta.get("committing")
    assert record.events.read({"human"})[-1]["permits"] == preview.permits


def test_nothing_to_approve(ready: tuple, capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    git(["restore", "--", "answer.txt"], wt.path)
    git(["add", "-A"], wt.path)
    assert invoke(env, "approve", "T1", "--yes") == 2
    assert "nothing to commit" in capsys.readouterr().err
    meta = env.store.load("T1").meta
    assert meta["state"] == "awaiting_human" and "commit" not in meta
    assert wt.path.exists()
    assert git(["rev-parse", "HEAD"], wt.path).strip() == wt.base_commit


@pytest.mark.parametrize("problem", ["branch", "dirty", "staged", "conflict", "patch"])
def test_approval_failure_retains_commit(ready: tuple, problem: str,
                                        monkeypatch: pytest.MonkeyPatch,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    if problem == "branch":
        git(["checkout", "-b", "other"], wt.repo)
    elif problem in {"dirty", "staged", "conflict"}:
        (wt.repo / "answer.txt").write_bytes(b"base edit\n")
        if problem in {"staged", "conflict"}:
            git(["add", "answer.txt"], wt.repo)
        if problem == "conflict":
            git(["commit", "-m", "conflicting edit"], wt.repo)
    else:
        def fail(*args: object) -> Path:
            raise WorktreeError("patch export failed")
        monkeypatch.setattr(cli, "export_commit_patch", fail)
    before = git(["rev-parse", "HEAD"], wt.repo)
    assert invoke(env, "approve", "T1", "--yes", "--merge") == 2
    meta = env.store.load("T1").meta
    assert meta["state"] == "awaiting_human"
    assert meta["commit"] == git(["rev-parse", "HEAD"], wt.path).strip()
    assert "retained" in capsys.readouterr().err
    assert wt.path.exists()
    assert git(["rev-parse", "HEAD"], wt.repo) == before
    assert not (wt.repo / ".git" / "MERGE_HEAD").exists()
    if problem == "conflict":
        assert not git(["status", "--porcelain"], wt.repo)


@pytest.mark.parametrize("state", ["awaiting_human", "merged", "failed", "abandoned"])
def test_clean(ready: tuple, state: str) -> None:
    env, record, wt = ready
    record.update(state=state, commit=wt.base_commit)
    assert invoke(env, "clean", "T1") == (2 if state == "awaiting_human" else 0)
    assert wt.path.exists() == (state == "awaiting_human")
    assert git(["branch", "--list", wt.branch], wt.repo)
    assert env.store.load("T1").state.value == state
    if state != "awaiting_human":
        assert invoke(env, "clean", "T1", "--delete-branch") == 0


def test_clean_refuses_unmerged_branch(ready: tuple) -> None:
    env, record, wt = ready
    assert invoke(env, "approve", "T1", "--yes", "--keep-worktree") == 0
    assert invoke(env, "clean", "T1", "--delete-branch") == 2
    assert wt.path.exists()
    assert git(["branch", "--list", wt.branch], wt.repo)


def record_commit(record: TaskRecord, wt: Worktree) -> str:
    sha = commit_all(wt, "approved", exclude={"validation.txt"}, exclude_globs=["**/*.obj"])
    record.update(commit=sha)
    return sha


@pytest.mark.parametrize("manual", [False, True])
def test_cleanup_failure_is_nonfatal(ready: tuple, monkeypatch: pytest.MonkeyPatch,
                                    capsys: pytest.CaptureFixture[str], manual: bool) -> None:
    env, record, wt = ready
    env.config.project("demo").delete_branch_after_merge = True
    monkeypatch.setattr(cli, "load_config", lambda path: env.config)
    if manual:
        record_commit(record, wt)
        merge_into_base(wt.repo, wt.branch, "main")

    def fail(*args: object, **kwargs: object) -> None:
        raise WorktreeError("sandbox-owned directory")

    monkeypatch.setattr(cli, "remove_worktree", fail)
    flag = "--mark-merged" if manual else "--merge"
    assert invoke(env, "approve", "T1", "--yes", flag) == 0
    record = env.store.load("T1")
    assert record.state == State.MERGED
    assert record.meta["cleanup_pending"] and not record.meta["worktree_removed"]
    assert record.meta["branch_delete_pending"] and not record.meta["branch_deleted"]
    assert git(["branch", "--list", wt.branch], wt.repo)
    assert record.events.read({"error"})[-1]["reason"] == "worktree_cleanup_failed"
    assert "Warning:" in capsys.readouterr().err
    assert "cleanup pending" in (record.dir / "report.md").read_text(encoding="utf-8")
    assert invoke(env, "status") == 0
    assert capsys.readouterr().out.splitlines()[-1].endswith("\tCLEANUP")
    assert invoke(env, "report", "T1") == 0
    assert "cleanup pending" in capsys.readouterr().out
    assert invoke(env, "approve", "T1", "--yes", flag) == 2
    assert "cannot approve state merged" in capsys.readouterr().err
    monkeypatch.setattr(cli, "remove_worktree", remove_worktree)
    assert invoke(env, "clean", "T1") == 0
    assert not env.store.load("T1").meta["cleanup_pending"]
    assert env.store.load("T1").meta["branch_deleted"]
    assert not git(["branch", "--list", wt.branch], wt.repo)
    assert "cleanup pending" not in (record.dir / "report.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("gone,merged,patch_exists", [
    (True, False, False), (False, True, True), (True, True, False), (False, False, False),
])
def test_retry_approval(ready: tuple, gone: bool, merged: bool, patch_exists: bool) -> None:
    env, record, wt = ready
    sha = record_commit(record, wt)
    if patch_exists:
        cli.export_commit_patch(wt, sha, record.dir / "approved.patch")
    if merged:
        merge_into_base(wt.repo, wt.branch, "main")
    if gone:
        remove_worktree(wt)
    assert invoke(env, "approve", "T1", "--yes", "--merge") == 0
    record = env.store.load("T1")
    assert record.meta["commit"] == sha
    assert (record.dir / "approved.patch").read_bytes()
    event = record.events.read({"human"})[-1]
    assert "commit" in event["skipped"]
    assert ("patch" in event["skipped"]) == patch_exists
    assert ("merge" in event["skipped"]) == merged
    assert ("remove_worktree" in event["skipped"]) == gone
    assert not event["cleanup_pending"]
    if merged:
        assert record.meta["merge_skipped"] == "already merged"
    assert record.meta["merge_commit"] == git(["rev-parse", "main"], wt.repo).strip()


@pytest.mark.parametrize("change", ["tracked", "untracked", "committed", "staged", "index_only"])
def test_retry_refuses_extra_changes(ready: tuple, change: str,
                                    capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    record_commit(record, wt)
    path = "extra.txt" if change == "untracked" else "answer.txt"
    (wt.path / path).write_bytes(b"extra\n")
    if change in {"committed", "staged", "index_only"}:
        git(["add", path], wt.path)
    if change == "index_only":
        (wt.path / path).write_bytes(b"approved\n")
    if change == "committed":
        git(["commit", "-m", "extra"], wt.path)
    assert invoke(env, "approve", "T1", "--yes", "--merge") == 2
    assert "beyond recorded commit" in capsys.readouterr().err
    assert env.store.load("T1").state == State.AWAITING_HUMAN


@pytest.mark.parametrize("source", ["explicit", "meta", "branch"])
def test_mark_merged(ready: tuple, source: str) -> None:
    env, record, wt = ready
    sha = record_commit(record, wt)
    if source != "meta":
        record.update(commit=None)
    merge_into_base(wt.repo, wt.branch, "main")
    flags = ["--commit", sha] if source == "explicit" else []
    assert invoke(env, "approve", "T1", "--mark-merged", "--yes", *flags) == 0
    record = env.store.load("T1")
    assert record.state == State.MERGED
    assert record.meta["commit"] == sha
    assert record.meta["manual"] and record.meta["merged"]
    event = record.events.read({"human"})[-1]
    assert event["action"] == "mark_merged" and event["commit"] == sha
    assert not wt.path.exists()


def test_mark_merged_refusal(ready: tuple, monkeypatch: pytest.MonkeyPatch,
                           capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    record_commit(record, wt)
    assert invoke(env, "approve", "T1", "--mark-merged", "--yes") == 2
    assert "not an ancestor" in capsys.readouterr().err
    assert env.store.load("T1").state == State.AWAITING_HUMAN
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("T1\n"))
    assert invoke(env, "approve", "T1", "--mark-merged") == 2
    assert "--yes" in capsys.readouterr().err


@pytest.mark.parametrize("flags", [["--merge"], ["--message", "message"]])
def test_mark_merged_exclusive(ready: tuple, flags: list[str]) -> None:
    env, _, _ = ready
    with pytest.raises(SystemExit) as error:
        invoke(env, "approve", "T1", "--mark-merged", "--yes", *flags)
    assert error.value.code == 2


def test_retry_confirmation_without_worktree(ready: tuple, monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    record_commit(record, wt)
    remove_worktree(wt)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "T1")
    assert invoke(env, "approve", "T1", "--merge") == 0
    assert "answer.txt" in capsys.readouterr().out


def test_clean_missing_worktree_clears_pending(ready: tuple) -> None:
    env, record, wt = ready
    record.update(state="merged", cleanup_pending=True)
    remove_worktree(wt)
    assert invoke(env, "clean", "T1") == 0
    assert env.store.load("T1").meta["cleanup_pending"] is False


@pytest.mark.parametrize("keep", [False, True])
def test_recorded_branches_through_approval(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str], keep: bool) -> None:
    env = pipeline_env
    env.config.approvals.allow_yes = True
    project = env.config.project("demo")
    if keep:
        project.delete_branch_after_merge = False
    git(["switch", "-c", "topic/alpha"], project.repo)
    git(["commit", "--allow-empty", "-m", "Topic start"], project.repo)
    start = git(["rev-parse", "HEAD"], project.repo).strip()
    project.branch_name = "{project}/{base}/{id}"
    env.config.limits.max_parallel_workers = 0
    monkeypatch.setattr(cli, "load_config", lambda path: env.config)
    assert invoke(env, "submit", str(env.spec), "--base", "topic/alpha") == 0
    project.base_branch = "unrelated"
    project.branch_name = "changed/{id}"
    record = drive_task(env.config, env.store.load("T1"))
    assert record.meta["base_commit"] == start and record.meta["branch"] == "demo/topic/alpha/T1"
    record.update(state="awaiting_human")
    git(["switch", "main"], project.repo)
    main = git(["rev-parse", "main"], project.repo)
    assert ops.approval_preview(env.config, env.store, "T1").base_branch == "topic/alpha"
    assert invoke(env, "approve", "T1", "--yes", "--merge") == 2
    error = capsys.readouterr().err
    assert "git -C" in error and "switch topic/alpha" in error
    git(["switch", "topic/alpha"], project.repo)
    assert invoke(env, "approve", "T1", "--yes", "--merge") == 0
    assert git(["rev-parse", "main"], project.repo) == main
    assert git(["rev-parse", "HEAD^1"], project.repo).strip() == start
    assert bool(git(["branch", "--list", record.meta["branch"]], project.repo)) == keep
    assert env.store.load(record.id).meta["branch_deleted"] is not keep
    assert invoke(env, "clean", "T1", "--delete-branch") == 0
    assert "topic/alpha" in (project.notes_dir / "T1.md").read_text(encoding="utf-8")


def test_mark_merged_checks_recorded_base(ready: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    env, record, wt = ready
    git(["branch", "topic/target"], wt.repo)
    record.update(base_branch="topic/target")
    sha = record_commit(record, wt)
    merge_into_base(wt.repo, wt.branch, "main")
    monkeypatch.setattr(cli, "load_config", lambda path: env.config)
    assert invoke(env, "approve", record.id, "--yes", "--mark-merged") == 2
    assert env.store.load(record.id).state == State.AWAITING_HUMAN
    git(["switch", "topic/target"], wt.repo)
    git(["merge", "--ff-only", sha], wt.repo)
    assert invoke(env, "approve", record.id, "--yes", "--mark-merged") == 0


def test_rebase_requires_worktree(ready: tuple, monkeypatch: pytest.MonkeyPatch,
                                  capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    record_commit(record, wt)
    remove_worktree(wt)
    env.config.project("demo").merge_method = "rebase"
    monkeypatch.setattr(cli, "load_config", lambda path: env.config)
    assert invoke(env, "approve", record.id, "--yes", "--merge") == 2
    assert "task worktree is missing" in capsys.readouterr().err
    assert env.store.load(record.id).state == State.AWAITING_HUMAN


@pytest.mark.parametrize(("method", "advance", "delete"), [
    ("squash", False, False), ("squash", True, True), ("ff-only", False, True), ("rebase", True, False),
])
def test_merge_methods(ready: tuple, method: str, advance: bool, delete: bool,
                       monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    project = env.config.project("demo")
    project.merge_method, project.delete_branch_after_merge = method, delete
    monkeypatch.setattr(cli, "load_config", lambda path: env.config)
    if advance:
        git(["commit", "--allow-empty", "-m", "Base advanced"], wt.repo)
    parent = git(["rev-parse", "HEAD"], wt.repo).strip()
    custom = ["--message", "Selected title"] if delete else []
    assert invoke(env, "approve", record.id, "--yes", "--merge", *custom) == 0
    assert f"Branch deleted: {delete}" in capsys.readouterr().out
    record = env.store.load(record.id)
    assert git(["show", "-s", "--format=%P", "HEAD"], wt.repo).strip() == parent
    assert (wt.repo / "answer.txt").read_bytes() == b"approved\n"
    assert bool(git(["branch", "--list", wt.branch], wt.repo)) != delete
    event = record.events.read({"human"})[-1]
    assert (event["merge_method"], event["branch_deleted"]) == (method, delete)
    if method == "squash":
        assert record.meta["merged_via"] == "squash"
        expected = "Selected title" if delete else f"{record.id}: {record.meta['title']}"
        assert git(["show", "-s", "--format=%s", "HEAD"], wt.repo).strip() == expected
        assert invoke(env, "clean", record.id, "--delete-branch") == 0
    else:
        assert git(["rev-parse", "HEAD"], wt.repo).strip() == record.meta["commit"]


@pytest.mark.parametrize(("method", "hint"), [("ff-only", "base branch has new commits"),
                                              ("squash", "approval failed"), ("rebase", "answer.txt")])
def test_diverged_merge_failure(ready: tuple, method: str, hint: str, monkeypatch: pytest.MonkeyPatch,
                                capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    env.config.project("demo").merge_method = method
    monkeypatch.setattr(cli, "load_config", lambda path: env.config)
    (wt.repo / "answer.txt").write_bytes(b"conflict\n")
    git(["commit", "-am", "Base advanced"], wt.repo)
    before = git(["rev-parse", "HEAD"], wt.repo)
    assert invoke(env, "approve", record.id, "--yes", "--merge") == 2
    assert hint in capsys.readouterr().err
    assert env.store.load(record.id).state == State.AWAITING_HUMAN
    assert git(["rev-parse", "HEAD"], wt.repo) == before
    assert not git(["status", "--porcelain"], wt.repo)
    assert git(["branch", "--show-current"], wt.path).strip() == wt.branch
    assert not git(["ls-files", "--unmerged"], wt.path)


def test_sandbox_delete_adapter(ready: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    env, _, wt = ready
    project = env.config.project("demo")
    cmd = env.root / ("cmd.exe" if os.name == "nt" else "cmd")
    cmd.touch(mode=0o755)
    env.config.codex.env.update(PATH=str(env.root), PATHEXT=".EXE")
    calls: list[tuple[list[str], dict]] = []

    def execute(args: list[str], **kwargs: object) -> object:
        calls.append((args, kwargs))
        return SimpleNamespace(exit_code=0)

    worker = SimpleNamespace(supports_sandbox_exec=lambda: True, sandbox_exec=execute)
    monkeypatch.setattr(cli, "get_worker", lambda *args: worker)
    delete = cli._sandbox_delete(env.config, project)
    assert delete is not None
    assert delete(wt.path, wt.path.parent)
    assert delete(wt.path, wt.path.parent)
    args, kwargs = calls[0]
    assert args == [str(cmd), "/c", "rd", "/s", "/q", str(wt.path)]
    assert kwargs["cwd"] == wt.path.parent and kwargs["sandbox"] == project.sandbox
    assert kwargs["timeout_s"] == 120
    assert kwargs["log_path"].parent == env.config.server.data_dir / "logs"
    assert kwargs["log_path"] != calls[1][1]["log_path"]

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("unavailable")

    worker.sandbox_exec = fail
    assert not delete(wt.path, wt.path.parent)
    worker.supports_sandbox_exec = lambda: False
    assert cli._sandbox_delete(env.config, project) is None


@pytest.fixture
def stopped(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> PipelineEnv:
    env = pipeline_env
    env.config.approvals.allow_yes = True
    configure_install(env)
    assert env.run().state == State.FAILED
    monkeypatch.setattr(cli, "load_config", lambda path: env.config)
    monkeypatch.setattr(cli, "schedule", lambda config, store, launch: [])
    return env


def test_accept_dependencies(stopped: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                             capsys: pytest.CaptureFixture[str]) -> None:
    env = stopped
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("wrong\nT1\n"))
    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)
    assert invoke(env, "approve", "T1", "--dependencies") == 2
    assert "accepted_prepare" not in env.store.load("T1").meta
    assert invoke(env, "approve", "T1", "--dependencies") == 0
    out = capsys.readouterr().out
    assert "answer.txt" in out and "1 file changed" in out and "Type T1" in out
    record = env.store.load("T1")
    assert record.state == State.QUEUED and record.meta["resume_mode"] == "verify"
    action = next(event for event in record.events.read({"human"}) if event["action"] == "accept_dependencies")
    assert action["by"] == "cli" and action["inputs"] == ["answer.txt"]
    assert action["digest"] == record.meta["accepted_prepare"] == record.events.read({"error"})[-1]["digest"]
    drive_task(env.config, record)
    assert record.state == State.AWAITING_REVIEW and record.events.read({"check"})[-1]["ok"]
    assert len(env.history()) == 1
    assert [e["changed_inputs"] for e in record.events.read({"prepare"})] == [[], ["answer.txt"]]
    path = Path(record.meta["worktree"])
    assert (path / "installed.tmp").read_text(encoding="utf-8") == "fixed\n"
    (path / "answer.txt").write_bytes(b"another change")
    comments = env.root / "comments.md"
    comments.write_text("Try again.", encoding="utf-8")
    record.update(review_comments_path=str(comments))
    record.transition(State.CHANGES_REQUESTED)
    drive_task(env.config, record)
    assert record.state == State.FAILED and record.events.read({"state"})[-1]["reason"] == "dependency_change"
    assert len(env.history()) == 1 and len(record.events.read({"prepare"})) == 2


@pytest.mark.parametrize("problem", ["state", "reason", "changed", "during_confirmation"])
def test_refuse_dependencies(stopped: PipelineEnv, problem: str, monkeypatch: pytest.MonkeyPatch) -> None:
    env = stopped
    record = env.store.load("T1")
    path = Path(record.meta["worktree"]) / "answer.txt"
    flags = ["--yes"]
    if problem == "state":
        record.update(state="awaiting_human")
    elif problem == "reason":
        record.events.append("state", round=record.round, to="failed", reason="prepare_failed")
    elif problem == "changed":
        path.write_bytes(b"different")
    else:
        flags = []
        monkeypatch.setattr(cli.sys, "stdin", io.StringIO())
        monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)

        def confirm(prompt: str) -> str:
            path.write_bytes(b"different")
            return "T1"

        monkeypatch.setattr("builtins.input", confirm)
    assert invoke(env, "approve", "T1", "--dependencies", *flags) == 2
    assert "accepted_prepare" not in env.store.load("T1").meta


@pytest.mark.parametrize("flags", [["--merge"], ["--mark-merged"], ["--keep-worktree"],
                                   ["--message", "demo"], ["--commit", "HEAD"]])
def test_dependencies_exclusive(flags: list[str]) -> None:
    with pytest.raises(SystemExit) as error:
        cli.main(["approve", "T1", "--dependencies", "--yes", *flags])
    assert error.value.code == 2


def test_hook_denies_dependency_approval() -> None:
    assert claude_hook.PATTERN.search("orch approve t1 --dependencies --yes")


def test_changed_input_after_review_cannot_be_approved(ready: tuple[PipelineEnv, TaskRecord, Worktree]) -> None:
    env, record, wt = ready
    configure_install(env)
    with pytest.raises(ops.OpsError, match="dependency_change"):
        ops.approve(env.config, env.store, record.id, by="cli")
    assert env.store.load(record.id).state == State.FAILED
    assert record.events.read({"error"})[-1]["changed_inputs"] == ["answer.txt"]
    assert git(["rev-parse", "HEAD"], wt.path).strip() == wt.base_commit


@pytest.mark.parametrize(("autocrlf", "content"), [
    ("false", b"one\ntwo\n"), ("true", b"one\ntwo\n"), ("true", b"one\r\ntwo\n"),
])
def test_approve_after_dependency_acceptance(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                            autocrlf: str, content: bytes) -> None:
    env = pipeline_env
    env.config.approvals.allow_yes = True
    project = env.config.project("demo")
    git(["config", "core.autocrlf", autocrlf], project.repo)
    configure_install(env)
    project.prepare[0].inputs.append("demo.lock")
    run_turn = pipeline._TaskDriver._run_worker_turn

    def add_input(driver: pipeline._TaskDriver, prompt: str, cwd: Path) -> WorkerTurn:
        turn = run_turn(driver, prompt, cwd)
        (cwd / "demo.lock").write_bytes(content)
        return turn

    monkeypatch.setattr(pipeline._TaskDriver, "_run_worker_turn", add_input)
    monkeypatch.setattr(cli, "load_config", lambda path: env.config)
    monkeypatch.setattr(cli, "schedule", lambda config, store, launch: [])
    record = env.run()
    assert record.state == State.FAILED
    assert "demo.lock" in record.events.read({"error"})[-1]["changed_inputs"]
    assert invoke(env, "approve", "T1", "--dependencies", "--yes") == 0
    record = drive_task(env.config, env.store.load("T1"))
    assert record.state == State.AWAITING_REVIEW and record.events.read({"check"})[-1]["ok"]
    ops.review(env.config, env.store, "T1", verdict="pass", by="demo")
    assert invoke(env, "approve", "T1", "--yes", "--keep-worktree") == 0
    record = env.store.load("T1")
    assert record.state == State.APPROVED
    assert git(["show", record.meta["commit"] + ":demo.lock"], project.repo) == "one\ntwo\n"


def test_approval_rejects_different_committed_input(stopped: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = stopped
    assert invoke(env, "approve", "T1", "--dependencies", "--yes") == 0
    record = drive_task(env.config, env.store.load("T1"))
    assert record.state == State.AWAITING_REVIEW
    ops.review(env.config, env.store, "T1", verdict="pass", by="demo")

    def different_blob(wt: Worktree, message: str, *, exclude: set[str], exclude_globs: list[str]) -> str:
        path = wt.path / "answer.txt"
        accepted = path.read_bytes()
        path.write_bytes(b"different\n")
        try:
            return commit_all(wt, message, exclude=exclude, exclude_globs=exclude_globs)
        finally:
            path.write_bytes(accepted)

    monkeypatch.setattr(ops, "commit_all", different_blob)
    with pytest.raises(StoreError, match="unaccepted dependency inputs in commit: answer.txt"):
        ops.approve(env.config, env.store, record.id, by="cli")
    assert env.store.load("T1").state == State.AWAITING_HUMAN


@pytest.mark.parametrize("action", ["approve", "mark", "clean"])
def test_integrating_refused(ready: tuple, action: str, capsys: pytest.CaptureFixture[str]) -> None:
    env, record, wt = ready
    record.update(integrating={"branch": "dev/demo"}, state="merged" if action == "clean" else "awaiting_human")
    if action == "clean":
        assert invoke(env, "clean", record.id) == 2
        assert "resume the run" in capsys.readouterr().err
    else:
        with pytest.raises(ops.OpsError, match="resume the run"):
            ops.approve(env.config, env.store, record.id, mark_merged=action == "mark", by="cli")
    assert wt.path.exists() and env.store.load(record.id).meta == record.meta
