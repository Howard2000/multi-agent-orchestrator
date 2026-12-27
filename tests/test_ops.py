"""Shared L1 operations and their CLI presentation."""

from dataclasses import replace
import json
import os
from pathlib import Path

import pytest

from orch import cli, ops, store as storage
from orch.config import Config, Limits, Profile, Project, Routing, ServerConfig
from orch.states import State
from orch.store import StoreError, TaskRecord, TaskStore
from orch.taskspec import TaskSpecError
from orch.worktree import create_worktree, git
from orch.taskspec import parse_task
from test_worktree import init_repo


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    profiles = {name: Profile(name, "model", "low") for name in ("default", "other")}
    project = Project("demo", init_repo(tmp_path, monkeypatch), "main", tmp_path / "wt")
    return Config(tmp_path / "orch.yaml", ServerConfig(data_dir=tmp_path / "data"),
                  {}, profiles, [], Routing([], "default"), Limits(), {"demo": project})


@pytest.fixture
def store(config: Config) -> TaskStore:
    return TaskStore(config.server.data_dir)


@pytest.fixture
def spec(tmp_path: Path) -> Path:
    path = tmp_path / "task.md"
    path.write_text("---\nid: T-1\nproject: demo\ntitle: Example\ndepends_on: [T-0]\n---\nWork\n",
                    encoding="utf-8")
    return path


def launch(record: TaskRecord) -> int:
    record.transition(State.PREPARING)
    return 123


def test_submit_and_schedule(config: Config, store: TaskStore, spec: Path) -> None:
    with pytest.raises(TaskSpecError, match="unmet dependencies: T-0"):
        ops.submit(config, store, spec, launch=launch, by="cli")
    assert not store.exists("T-1")
    config.limits.max_parallel_workers = 0
    result = ops.submit(config, store, spec, profile="other", ignore_deps=True, launch=launch, by="cli")
    record = store.load(result.id)
    assert result == ops.Submitted("T-1", "queued", None, True, 0, 0, str(record.dir / "driver.log"))
    assert record.meta["ignore_deps"] and record.meta["profile"] == "other"
    event, = record.events.read({"human"})
    assert (event["action"], event["by"]) == ("submit", "cli")
    config.limits.max_parallel_workers = 1
    assert ops.schedule_now(config, store, launch=launch) == ops.Scheduled(["T-1"], 0, 1)
    assert store.load("T-1").state == State.PREPARING


@pytest.mark.parametrize("point", ["description", "queued", "before_rename", "after_rename"])
def test_submission_publication(config: Config, store: TaskStore, spec: Path,
                                monkeypatch: pytest.MonkeyPatch, point: str) -> None:
    previous = store.create(replace(parse_task(spec), id="T-0", source=None), "default")
    previous.update(state="merged")
    previous.events.append("review", verdict="pass", open_issues=[{"for": "T-1", "text": "Check parser."}])
    config.limits.max_parallel_workers = 0
    rename = storage._replace_with_retry
    transition = TaskRecord.transition

    def publish(src: Path, dst: Path) -> None:
        if dst.name == "meta.json" and point == "description":
            raise KeyboardInterrupt
        if dst == store.tasks_dir / "T-1":
            assert (config.server.data_dir / "scheduler.lock").exists()
            assert [r.id for r in store.list()] == ["T-0"]
            if point == "before_rename":
                raise KeyboardInterrupt
        rename(src, dst)
        if dst == store.tasks_dir / "T-1" and point == "after_rename":
            raise KeyboardInterrupt

    def queue(record: TaskRecord, dst: State) -> None:
        transition(record, dst)
        if point == "queued":
            raise KeyboardInterrupt

    with monkeypatch.context() as mp:
        mp.setattr(storage, "_replace_with_retry", publish)
        mp.setattr(TaskRecord, "transition", queue)
        with pytest.raises(KeyboardInterrupt):
            ops.submit(config, store, spec, ignore_deps=True, launch=launch, by="autopilot")
    if point != "after_rename":
        assert [r.id for r in store.list()] == ["T-0"]
        assert not (store.tasks_dir / "T-1").exists()
        ops.submit(config, store, spec, ignore_deps=True, launch=launch, by="autopilot")
    assert not list(store.tasks_dir.glob(".submit-*"))
    record = store.load("T-1")
    assert record.state == State.QUEUED and record.meta["ignore_deps"]
    assert record.spec().id == record.id and record.meta["base_branch"] == "main"
    draft, pack, queued, submitted = record.events.read()
    assert [draft["to"], queued["to"]] == ["draft", "queued"]
    assert pack["carried"] == [{"from": "T-0", "for": "T-1", "text": "Check parser.",
                                "id": "T-0#1", "hash": "476629003b1ff3fc"}]
    assert submitted["action"] == "submit" and submitted["by"] == "autopilot"


@pytest.mark.parametrize("legacy", ["draft", "description", "events", "corrupt"])
def test_submit_legacy_directory(config: Config, store: TaskStore, spec: Path, legacy: str) -> None:
    directory = store.tasks_dir / "T-1"
    if legacy == "draft":
        store.create(parse_task(spec), "other")
    else:
        directory.mkdir(parents=True)
        (directory / "task.md").touch()
        (directory / ".meta.demo.tmp").touch()
        (directory / ".meta.lock").touch()
    if legacy in {"events", "corrupt"}:
        evidence = directory / ("events.jsonl" if legacy == "events" else "meta.json")
        evidence.write_text("{", encoding="utf-8")
        with pytest.raises(StoreError, match="T-1"):
            ops.submit(config, store, spec, ignore_deps=True, launch=launch, by="cli")
        assert evidence.read_text(encoding="utf-8") == "{"
        return
    ops.submit(config, store, spec, ignore_deps=True, launch=launch, by="cli")
    record = store.load("T-1")
    assert record.state == State.PREPARING and record.meta["profile"] == "default"
    with pytest.raises(StoreError, match="already exists"):
        ops.submit(config, store, spec, ignore_deps=True, launch=launch, by="cli")


@pytest.fixture
def failed(config: Config, store: TaskStore, spec: Path) -> TaskRecord:
    result = ops.submit(config, store, spec, ignore_deps=True, launch=launch, by="cli")
    assert not result.waiting and result.pid == 123
    record = store.load(result.id)
    record.update(worktree=str(spec.parent), session="session")
    record.transition(State.FAILED, reason="previous failure")
    return record


@pytest.mark.parametrize("profile", [None, "other"])
def test_reopen(config: Config, store: TaskStore, failed: TaskRecord, profile: str | None) -> None:
    with pytest.raises(ops.OpsError, match="unknown profile") as exc:
        ops.reopen(config, store, failed.id, profile="missing", launch=launch, by="tui")
    assert exc.value.status == 400 and store.load(failed.id).state == State.FAILED
    result = ops.reopen(config, store, failed.id, reason="retry", profile=profile, launch=launch, by="tui")
    record = store.load(failed.id)
    assert result.state == "preparing" and record.meta["profile"] == (profile or "default")
    event = record.events.read({"human"})[-1]
    assert (event["action"], event["by"], event["reason"]) == ("reopen", "tui", "retry")
    assert event["previous_reason"] == "previous failure"
    if profile is None:
        assert "profile_from" not in event and "profile_to" not in event
    else:
        assert (event["profile_from"], event["profile_to"]) == ("default", profile)


def test_reopen_rejected_before_profile_switch(config: Config, store: TaskStore, failed: TaskRecord) -> None:
    failed.update(pid=os.getpid())
    with pytest.raises(StoreError, match="still finishing"):
        ops.reopen(config, store, failed.id, profile="other", launch=launch, by="api")
    assert store.load(failed.id).meta["profile"] == "default"
    assert len(failed.events.read({"human"})) == 1


@pytest.mark.parametrize("live", [True, False])
def test_abort(config: Config, store: TaskStore, spec: Path, live: bool) -> None:
    result = ops.submit(config, store, spec, ignore_deps=True, launch=launch, by="cli")
    record = store.load(result.id)
    if live:
        record.update(pid=os.getpid())
    aborted = ops.abort(config, store, record.id, by="cli")
    assert aborted == ops.Aborted(record.id, "preparing" if live else "abandoned", live)
    assert (record.dir / "ABORT").exists() == live
    if not live:
        assert "State: abandoned" in (record.dir / "report.md").read_text(encoding="utf-8")
    event = record.events.read({"human"})[-1]
    assert (event["action"], event["by"]) == ("abort", "cli")


def test_cli_reopen_profile(config: Config, failed: TaskRecord, monkeypatch: pytest.MonkeyPatch,
                            capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "load_config", lambda path: config)
    monkeypatch.setattr(cli, "_launch_driver", lambda config, record: launch(record))
    assert cli.main(["--config", str(config.path), "reopen", failed.id, "--profile", "other", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "id": failed.id, "state": "preparing", "pid": 123, "log": str(failed.dir / "driver.log"),
    }
    event = failed.events.read({"human"})[-1]
    assert (event["action"], event["by"], event["profile_to"]) == ("reopen", "cli", "other")


def test_fail_review_rejects_another_state(config: Config, store: TaskStore, spec: Path) -> None:
    record = store.create(parse_task(spec), "default")
    with pytest.raises(StoreError, match="draft"):
        ops.fail_review(config, store, record.id, ["answer.txt"])
    assert store.load(record.id).state == State.DRAFT
    assert not record.events.read({"error"})


@pytest.mark.parametrize("same", [True, False])
def test_report_last_successful_reviewer(store: TaskStore, spec: Path, same: bool) -> None:
    record = store.create(parse_task(spec), "default")
    assert "Reviewer:" not in ops.task_report(record)
    for job, name, ok in [("review", "old", True), ("review", "deep", True),
                          ("review", "failed", False), ("spec", "writer", True)]:
        record.events.append("planner", job=job, ok=ok, profile=name, model="demo",
                             worker="codex", same_model=same)
    record.events.append("planner", job="review", ok=True)
    expected = "Reviewer: deep (demo)" + (", same model as the worker" if same else "")
    assert [line for line in ops.task_report(record).splitlines() if line.startswith("Reviewer:")] == [expected]


def test_approval(config: Config, store: TaskStore, spec: Path) -> None:
    record = store.create(parse_task(spec), "default")
    for operation, options in ((ops.approval_preview, {}), (ops.approve, {"by": "tui"})):
        with pytest.raises(ops.OpsError, match="cannot approve state draft") as exc:
            operation(config, store, record.id, **options)
        assert exc.value.status == 409
    project = config.project("demo")
    project.planning_dir = spec.parent / "planning"
    wt = create_worktree(project.repo, project.worktree_root, record.id, "main")
    record.update(state="awaiting_human", branch=wt.branch, base_commit=wt.base_commit,
                  worktree=str(wt.path), round=2, review_rounds=1, tokens_billable=321)
    record.events.append("review", verdict="pass", by="planner", round=2)
    (wt.path / "result.txt").write_text("result\n", encoding="utf-8")
    preview = ops.approval_preview(config, store, record.id)
    assert preview == ops.ApprovalPreview("T-1", "Example", "demo", wt.branch, "main", preview.diffstat,
                                          2, 1, "pass", 321, "merge-commit", "main", True, preview.merge_dir, True)
    # The main repo has the base checked out, so that is where --merge would run.
    assert Path(preview.merge_dir).resolve() == project.repo.resolve()
    assert "result.txt" in preview.diffstat
    result = ops.approve(config, store, record.id, by="tui")
    assert result == ops.Approved("T-1", git(["rev-parse", wt.branch], project.repo).strip(),
                                 str(record.dir / "approved.patch"), False, None, False, [])
    assert store.load(record.id).state == State.APPROVED
    assert record.events.read({"human"})[-1]["by"] == "tui"
    assert not wt.path.exists() and (record.dir / "report.md").exists()


@pytest.mark.parametrize(("frontmatter", "argument", "expected"), [
    (None, None, "main"), ("topic/spec", None, "topic/spec"), ("topic/spec", "topic/cli", "topic/cli"),
])
def test_submit_branch_precedence(config: Config, store: TaskStore, spec: Path,
                                  frontmatter: str | None, argument: str | None, expected: str) -> None:
    project = config.project("demo")
    for branch in ("topic/cli", "topic/spec"):
        git(["branch", branch], project.repo)
    project.branch_name = "{project}/{base}/{id}"
    config.limits.max_parallel_workers = 0
    if frontmatter:
        spec.write_text(spec.read_text(encoding="utf-8").replace("title:", f"base_branch: {frontmatter}\ntitle:"),
                        encoding="utf-8")
    ops.submit(config, store, spec, base_branch=argument, ignore_deps=True, launch=launch, by="cli")
    record = store.load("T-1")
    assert record.meta["base_branch"] == expected
    assert record.meta["branch"] == f"demo/{expected}/T-1"
    assert record.spec().base_branch == frontmatter
    assert record.events.read({"human"})[-1]["base_branch"] == expected


@pytest.mark.parametrize(("branch", "template"), [("missing", "{id}"), ("main~0", "{id}"),
                                                   ("", "{id}"), ("main", "{id}.lock")])
def test_submit_rejects_branch_before_creation(config: Config, store: TaskStore, spec: Path,
                                               branch: str, template: str) -> None:
    config.project("demo").branch_name = template
    with pytest.raises(ops.OpsError, match="branch") as error:
        ops.submit(config, store, spec, base_branch=branch, ignore_deps=True, launch=launch, by="cli")
    assert error.value.status == 400 and not (store.tasks_dir / "T-1").exists()


def test_abort_and_reopen_refuse_integrating(config: Config, store: TaskStore, failed: TaskRecord) -> None:
    failed.update(integrating={"branch": "dev/demo"})
    with pytest.raises(ops.OpsError, match="resume the run"):
        ops.abort(config, store, failed.id, by="cli")
    with pytest.raises(ops.OpsError, match="resume the run"):
        ops.reopen(config, store, failed.id, launch=launch, by="cli")
    assert store.load(failed.id).meta == failed.meta


def test_request_changes_one_write(config: Config, store: TaskStore, spec: Path,
                                   monkeypatch: pytest.MonkeyPatch) -> None:
    record = store.create(parse_task(spec), "default")
    record.update(state="awaiting_review", round=3, driver_recoveries=2, review_rounds=1,
                  pid=123, pid_created=4.5, foreground_command="old", children=[{"pid": 456}])
    monkeypatch.setattr(ops.psutil, "pid_exists", lambda pid: False)
    update = TaskRecord.update
    writes = []

    def publish(task: TaskRecord, **fields: object) -> None:
        review, = task.events.read({"review"})
        assert Path(review["comments_path"]).read_text(encoding="utf-8") == "Fix demo"
        writes.append(fields)
        update(task, **fields)

    monkeypatch.setattr(TaskRecord, "update", publish)
    ops.review(config, store, record.id, verdict="changes_requested", by="api", comments="Fix demo")
    fields, = writes
    assert fields["state"] == "changes_requested" and fields["review_pending"]
    assert fields["review_rounds"] == 2 and fields["driver_recoveries"] == 0
    assert fields["review_comments_path"] == str(record.dir / "reviews/r2.md")
    assert not any(fields[key] for key in ("pid", "pid_created", "foreground_command", "children"))
    assert record.events.tail(1)[0]["to"] == "changes_requested"
