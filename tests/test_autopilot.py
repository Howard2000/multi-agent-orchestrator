"""Milestone orchestration using the offline Git/pipeline sandbox."""

import ast
from dataclasses import asdict, replace
from datetime import datetime
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest
import yaml

from orch import autopilot, integration, planner
from orch.config import AntigravityConfig, ClaudeCodeConfig, Config, Profile, ReviewerConfig
from orch.events import EventLog
from orch.quota import worker_block
from orch.states import State
from orch.store import TaskRecord, TaskStore
from orch.taskspec import parse_task
from orch.workers import WorkerTurn
from orch.workers.claude_code import ClaudeCodeWorker
from orch.worktree import git
from test_pipeline import PipelineEnv, pipeline_env


def plan(env: PipelineEnv, *items: dict) -> None:
    path = env.config.project("demo").plan_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({
        "project": "demo", "milestones": [{"id": "M1", "title": "Release"}],
        "tasks": [{"title": i["id"] + " title", "milestone": "M1", **i} for i in items],
    }), encoding="utf-8")


class Scenario:
    def __init__(self, env: PipelineEnv) -> None:
        self.env = env
        self.directory = env.config.server.data_dir / "autopilot" / "demo" / "m1"
        self.events = EventLog(self.directory / "events.jsonl", "M1")
        self.usage = planner.PlannerUsage(10, 50, 2, 0.125)
        self.planner = SimpleNamespace(write_spec=Mock(side_effect=self.draft),
                                       review_task=Mock(side_effect=self.review),
                                       apply_review=planner.apply_review)
        self.integration = SimpleNamespace(create=integration.create, merge_task=Mock(side_effect=self.merge))
        self.states: dict[str, str] = {}
        self.verdicts: list[str] = []
        self.launches: list[str] = []
        plan(env, {"id": "A"})

    def draft(self, config: Config, project: str, task_id: str, **kwargs: Any) -> planner.SpecDraft:
        assert project == "demo"
        assert kwargs["title"] == task_id + " title"
        assert kwargs["milestone"] == "M1" and kwargs["base_branch"] == "dev/m1"
        assert kwargs["goal"] == "Release" and isinstance(kwargs["abort"], threading.Event)
        header = {"project": project, "id": task_id,
                  **{key: kwargs[key] for key in ("title", "milestone", "base_branch", "depends_on")}}
        return planner.SpecDraft("---\n" + yaml.safe_dump(header) + "---\nWork.\n", {}, self.usage)

    def review(self, config: Config, store: TaskStore, task_id: str, *,
               abort: threading.Event) -> planner.PlannerReview:
        verdict = self.verdicts.pop(0) if self.verdicts else "pass"
        return planner.PlannerReview(verdict, "Fix this", "Reviewed changes", self.usage)

    def launch(self, record: TaskRecord) -> int:
        self.launches.append(record.id)
        state = self.states.get(record.id, "awaiting_review")
        assert record.meta["base_branch"] == "dev/m1"
        record.update(tokens_billable=33)
        if state == "foreign_merge":
            record.update(state="merged", base_branch="main")
        elif state in {"failed", "abandoned"}:
            record.transition(State(state), reason="worker_error")
        elif state == "audit_violation":
            record.update(state="coding")
            record.transition(State.AWAITING_REVIEW, reason=state)
        else:
            record.update(state=state)
        return 10

    def merge(self, config: Config, store: TaskStore, task_id: str, *, by: str,
              reuse: bool = False) -> integration.IntegrationResult:
        record = store.load(task_id)
        assert by == "autopilot" and record.meta["base_branch"] == "dev/m1"
        assert record.events.read({"review"})[-1]["verdict"] == "pass"
        record.transition(State.MERGED)
        record.events.append("merge", by=by, base="dev/m1")
        return integration.IntegrationResult(task_id, "dev/m1", "c", "m", True, True, None, [])

    def run(self, **kwargs: Any) -> autopilot.RunState:
        kwargs.setdefault("sleep", self.unexpected_wait)
        return autopilot.run(self.env.config, "demo", "M1", planner_module=self.planner,
                             integration_module=self.integration, launch=self.launch, **kwargs)

    @staticmethod
    def unexpected_wait(seconds: float) -> None:
        raise AssertionError(f"unexpected wait for {seconds}s")

    def stopped(self, reason: str) -> autopilot.RunState:
        state = self.run()
        assert state.status == "stopped" and state.stop_reason == reason
        assert self.events.tail(1)[0]["step"] == "stopped"
        assert self.events.tail(1)[0]["reason"] == reason
        assert not self.directory.parent.with_suffix(".lock").exists()
        return state


@pytest.fixture
def scenario(pipeline_env: PipelineEnv) -> Scenario:
    return Scenario(pipeline_env)


def test_list_runs_retries_permission_error(pipeline_env: PipelineEnv) -> None:
    config = pipeline_env.config
    path = config.server.data_dir / "autopilot" / "demo" / "m1" / "state.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"status": "done"}', encoding="utf-8")
    with patch.object(Path, "read_text", side_effect=[PermissionError(), path.read_text(encoding="utf-8")]):
        assert autopilot.list_runs(config, "demo") == [{"status": "done", "dead": False}]


def test_dependencies_and_usage(scenario: Scenario) -> None:
    s = scenario
    plan(s.env, {"id": "B", "depends_on": ["A"], "start": "2026-01-01", "days": 1}, {"id": "A"})
    state = s.run()
    assert state.status == state.stop_reason == "completed"
    assert s.launches == ["A", "B"]
    assert [call.kwargs["depends_on"] for call in s.planner.write_spec.call_args_list] == [[], ["A"]]
    assert [call.kwargs["goal"] for call in s.planner.write_spec.call_args_list] == ["Release", "Release"]
    assert state.counters == dict(tasks_submitted=2, tasks_merged=2, failures=0, planner_calls=4)
    assert state.usage == dict(worker_tokens=66, planner_tokens=48, planner_cost_usd=0.5)
    assert [e["step"] for e in s.events.read()] == [
        "started", "branch_ready", "spec_written", "submitted", "reviewed", "merged",
        "spec_written", "submitted", "reviewed", "merged", "completed",
    ]
    assert all(e["type"] == "autopilot" for e in s.events.read())
    for task_id in s.launches:
        mirrored = s.env.store.load(task_id).events.read({"autopilot"})
        assert [e["step"] for e in mirrored] == ["spec_written", "submitted", "reviewed", "merged"]
        source = [e for e in s.events.read() if e.get("task_id") == task_id]
        for original, copy in zip(source, mirrored, strict=True):
            assert copy["task"] == task_id
            assert {k: v for k, v in original.items() if k not in {"task", "ts"}} == {
                k: v for k, v in copy.items() if k not in {"task", "ts"}
            }
    assert json.loads((s.directory / "state.json").read_text(encoding="utf-8")) == asdict(state)


def test_override(scenario: Scenario) -> None:
    s = scenario
    path = planner.spec_path(s.env.config, "demo", "A")
    path.parent.mkdir(parents=True)
    path.write_text("---\nid: A\nproject: demo\ntitle: Existing\nbase_branch: other\n---\n", encoding="utf-8")
    assert s.run().status == "completed"
    s.planner.write_spec.assert_not_called()
    event = next(e for e in s.events.read() if e["step"] == "submitted")
    assert event["base_branch"] == "dev/m1" and event["overridden_base_branch"] == "other"
    assert s.env.store.load("A").events.read({"human"})[0]["base_branch"] == "dev/m1"


@pytest.mark.parametrize("state,reason", [
    ("approved", "foreign_state:A"), ("foreign_merge", "foreign_state:A"),
    ("abandoned", "abandoned:A"), ("failed", "task_failed:A:worker_error"),
    ("audit_violation", "audit_violation:A"),
])
def test_task_stops(scenario: Scenario, state: str, reason: str) -> None:
    scenario.states["A"] = state
    result = scenario.stopped(reason)
    assert result.counters["failures"] == (state == "failed")
    stopped = scenario.env.store.load("A").events.read({"autopilot"})[-1]
    assert stopped["step"] == "stopped" and stopped["reason"] == reason
    scenario.planner.review_task.assert_not_called()
    scenario.integration.merge_task.assert_not_called()


def test_existing_over_budget_task(scenario: Scenario) -> None:
    s = scenario
    record = s.env.store.create(parse_task(s.env.spec), "quick")
    plan(s.env, {"id": record.id})
    record.update(state="coding", base_branch="dev/m1")
    record.transition(State.AWAITING_REVIEW, over_budget=True)
    result = s.stopped(f"task_over_budget:{record.id}")
    assert result.counters["planner_calls"] == 0
    s.planner.write_spec.assert_not_called()
    s.planner.review_task.assert_not_called()
    assert record.events.read({"autopilot"})[-1]["reason"] == result.stop_reason


def test_failure_skips_dependent(scenario: Scenario) -> None:
    s = scenario
    plan(s.env, {"id": "A"}, {"id": "B", "depends_on": ["A"]}, {"id": "C"})
    s.env.config.autopilot.max_failures = 2
    s.states["A"] = "failed"
    state = s.stopped("task_failed:A:worker_error")
    assert s.launches == ["A", "C"]
    assert state.counters["failures"] == state.counters["tasks_merged"] == 1


@pytest.mark.parametrize("rounds,reason", [(2, "completed"), (1, "review_rounds:A")])
def test_review_cycles(scenario: Scenario, rounds: int, reason: str) -> None:
    scenario.env.config.limits.max_review_rounds = rounds
    scenario.verdicts = ["changes_requested", "changes_requested", "pass"]
    state = scenario.run()
    assert state.stop_reason == reason
    assert state.status == ("completed" if rounds == 2 else "stopped")
    assert scenario.env.store.load("A").meta["review_rounds"] == rounds


@pytest.mark.parametrize("failure", ["integration_verify_failed", "integration_conflict", "integration_error"])
def test_integration_stops(scenario: Scenario, failure: str) -> None:
    merge = scenario.integration.merge_task
    if failure == "integration_error":
        merge.side_effect = integration.IntegrationError("unregistered branch")
    else:
        merge.side_effect = None
        merge.return_value = integration.IntegrationResult("A", "dev/m1", "c", None, False, False, failure, [])
    scenario.stopped(f"{failure}:A")
    assert scenario.events.tail(2)[0]["step"] == ("error" if failure == "integration_error" else "merge_failed")


@pytest.mark.parametrize("job", ["spec", "review"])
def test_planner_error_usage(scenario: Scenario, job: str) -> None:
    s = scenario
    method = s.planner.write_spec if job == "spec" else s.planner.review_task
    method.side_effect = planner.PlannerError("invalid output", s.usage)
    state = s.stopped("planner_error:A")
    calls = 1 if job == "spec" else 2
    assert state.usage["planner_tokens"] == 12 * calls
    assert state.usage["planner_cost_usd"] == 0.125 * calls
    assert state.counters["planner_calls"] == calls
    assert s.events.tail(2)[0]["step"] == "error"


@pytest.mark.parametrize("name,limit,submitted,merged", [
    ("max_tasks", 1, 1, 1), ("planner_token_budget", 11, 0, 0),
    ("planner_cost_budget_usd", 0.1, 0, 0), ("worker_token_budget", 32, 1, 0),
])
def test_budgets(scenario: Scenario, name: str, limit: float, submitted: int, merged: int) -> None:
    s = scenario
    setattr(s.env.config.autopilot, name, limit)
    plan(s.env, {"id": "A"}, {"id": "B"})
    state = s.stopped("budget:" + name)
    assert state.counters["tasks_submitted"] == submitted
    assert state.counters["tasks_merged"] == merged
    assert s.events.tail(2)[0]["step"] == "budget"


@pytest.mark.parametrize("mode", ["start", "resume"])
@pytest.mark.parametrize("worker,reason", [("agy", "read-only"), ("codex", "planner_cost_budget_usd")])
def test_reviewer_preflight(scenario: Scenario, mode: str, worker: str, reason: str) -> None:
    s = scenario
    config = s.env.config
    if worker == "codex":
        config.autopilot.planner_cost_budget_usd = 1.0
    if mode == "resume":
        stop = threading.Event()
        stop.set()
        assert s.run(stop_event=stop).stop_reason == "stop_requested"
        # The saved limit still applies after a config edit.
        config.autopilot.planner_cost_budget_usd = None
    config.workers["agy"] = AntigravityConfig("agy")
    config.profiles["review"] = Profile("review", "demo", "high", worker)
    config.roles.reviewer = ReviewerConfig("review")
    with pytest.raises(autopilot.AutopilotError, match=reason) as error:
        s.run(mode=mode)
    assert "roles.reviewer.profile" in str(error.value)
    assert not s.launches
    s.planner.write_spec.assert_not_called()
    s.planner.review_task.assert_not_called()


def test_missing_reported_cost_stops_before_apply(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    config.workers["claude"] = ClaudeCodeConfig("claude", "claude", [])
    config.profiles["review"] = Profile("review", "demo", "high", "claude")
    config.roles.reviewer = ReviewerConfig("review")
    config.autopilot.planner_cost_budget_usd = 1.0
    s.planner.review_task.side_effect = None
    s.planner.review_task.return_value = planner.PlannerReview("pass", "", "OK", planner.PlannerUsage(10))
    state = s.stopped("planner_error:A")
    assert state.usage["planner_tokens"] == 22 and state.usage["unpriced_planner_calls"] == 1
    assert not state.pending_planner and s.env.store.load("A").state == State.AWAITING_REVIEW


def prepare_review(scenario: Scenario) -> TaskRecord:
    env = scenario.env
    plan(env, {"id": "T1"})
    integration.create(env.config, "demo", "M1", by="autopilot")
    env.spec.write_text(env.spec.read_text(encoding="utf-8").replace(
        "id: T1", "id: T1\nbase_branch: dev/m1"), encoding="utf-8")
    record = env.run()
    assert record.meta["base_branch"] == "dev/m1"
    scenario.planner.review_task.side_effect = planner.review_task
    return record


def test_unpriced_retry_keeps_known_cost(scenario: Scenario) -> None:
    record = prepare_review(scenario)
    config = scenario.env.config
    config.workers["claude"] = ClaudeCodeConfig("claude", "claude", [])
    config.profiles["review"] = Profile("review", "demo", "high", "claude")
    config.roles.reviewer = ReviewerConfig("review")
    config.autopilot.planner_cost_budget_usd = 1.0
    first = WorkerTurn(session_id="demo", exit_code=0, final_message="invalid", tokens_in=10,
                       tokens_cached_in=2, tokens_out=4, tokens_reasoning_out=0, duration_s=1,
                       timed_out=False, aborted=False, errors=[], ok=True, cost_usd=0.125)
    retry = replace(first, exit_code=None, final_message="", timed_out=True, ok=False, cost_usd=None)
    with patch.object(ClaudeCodeWorker, "run_turn", side_effect=[first, retry]):
        state = scenario.stopped("planner_error:T1")
    assert state.usage["planner_cost_usd"] == 0.125
    assert state.usage["unpriced_planner_calls"] == 1
    assert state.usage["planner_tokens"] == 24
    event, = record.events.read({"planner"})
    assert not event["ok"] and "timed out" in event["error"]
    assert event["cost_usd"] is None and event["partial_cost_usd"] == 0.125


def test_reviewer_quota_resume_and_token_budget(scenario: Scenario) -> None:
    s = scenario
    env = s.env
    record = prepare_review(s)
    env.config.roles.reviewer = ReviewerConfig("deep")
    env.config.autopilot.planner_token_budget = 103
    env.config.codex.env["FAKE_CODEX_MODE"] = "quota"
    state = s.stopped("reviewer_quota:T1")
    assert state.current_task == record.id and not state.pending_planner
    assert env.store.load(record.id).state == State.AWAITING_REVIEW
    assert worker_block(env.config.server.data_dir, "codex", datetime.now().astimezone()) is None
    env.config.codex.env["FAKE_CODEX_MODE"] = "review-pass"
    resumed = s.run(mode="resume")
    assert resumed.status == "completed"
    assert resumed.usage["planner_tokens"] == 101 - 11 + 13
    assert s.planner.review_task.call_count == 2 and not s.launches
    assert [e["ok"] for e in record.events.read({"planner"})] == [False, True]
    assert (record.dir / "review-runs" / f"r{record.round}.2" / "r1.final.md").is_file()


def test_blocked_dependency(scenario: Scenario) -> None:
    plan(scenario.env, {"id": "A", "depends_on": ["outside"]})
    scenario.stopped("blocked:outside")
    scenario.planner.write_spec.assert_not_called()
    assert scenario.events.tail(2)[0]["dependencies"] == ["outside"]


def test_stop_between_waits(scenario: Scenario) -> None:
    s = scenario
    s.states["A"] = "coding"
    polls = 0

    def poll(seconds: float) -> None:
        nonlocal polls
        assert seconds == s.env.config.autopilot.poll_interval_s
        polls += 1
        if polls == 2:
            assert autopilot.stop(s.env.config, "demo") == s.directory
            assert autopilot.list_runs(s.env.config)[0]["status"] == "stopping"

    state = s.run(sleep=poll)
    assert state.status == "stopped" and state.stop_reason == "stop_requested"
    assert [e["step"] for e in s.events.read()].count("waiting") == 1
    assert s.events.tail(1)[0]["task_left_running"]
    assert s.env.store.load("A").state == State.CODING


@pytest.mark.parametrize("resume", [False, True])
def test_reuse_until_last_milestone_merge(scenario: Scenario, resume: bool) -> None:
    s = scenario
    items: list[dict] = [{"id": "A"}, {"id": "B", "depends_on": ["A"]}, {"id": "C", "depends_on": ["B"]}]
    if resume:
        plan(s.env, *items[:2])

        def stop_after_first(*args: Any, **kwargs: Any) -> integration.IntegrationResult:
            result = s.merge(*args, **kwargs)
            (s.directory / "STOP").touch()
            return result

        s.integration.merge_task.side_effect = stop_after_first
        s.stopped("stop_requested")
        s.integration.merge_task.side_effect = s.merge
    plan(s.env, *items)
    result = s.run(mode="resume") if resume else s.run()
    assert result.status == "completed" and s.launches == ["A", "B", "C"]
    assert [call.kwargs["reuse"] for call in s.integration.merge_task.call_args_list] == [True, True, False]


def test_dead_run_resumes_after_merge(scenario: Scenario) -> None:
    s = scenario
    plan(s.env, {"id": "A"}, {"id": "B"})

    def stop_after_merge(*args: Any, **kwargs: Any) -> integration.IntegrationResult:
        result = s.merge(*args, **kwargs)
        (s.directory / "STOP").touch()
        return result

    s.integration.merge_task.side_effect = stop_after_merge
    stopped = s.stopped("stop_requested")
    # Simulate death immediately after the integration transaction, before the
    # loop could publish the corresponding counter.
    data = asdict(stopped)
    data.update(status="running", pid=0, pending_action="merged")
    data["counters"]["tasks_merged"] = 0
    (s.directory / "state.json").write_text(json.dumps(data), encoding="utf-8")
    assert autopilot.list_runs(s.env.config)[0]["dead"]
    s.integration.merge_task.side_effect = s.merge
    result = s.run(mode="resume")
    assert result.status == "completed" and result.started == stopped.started
    assert result.counters == dict(tasks_submitted=2, tasks_merged=2, failures=0, planner_calls=4)
    assert result.usage["worker_tokens"] == 66 and result.usage["planner_tokens"] == 48
    assert [e["step"] for e in s.events.read()].count("resumed") == 1
    assert s.launches == ["A", "B"]


def test_project_lock(scenario: Scenario) -> None:
    s = scenario

    def concurrent(config: Config, project: str, milestone: str, *, by: str) -> integration.IntegrationBranch:
        with pytest.raises(autopilot.AutopilotError, match="already running"):
            autopilot.launch_background(config, project, milestone)
        return integration.create(config, project, milestone, by=by)

    s.integration.create = concurrent
    assert s.run().status == "completed"


def test_only_existing_merge_paths() -> None:
    package = Path(autopilot.__file__).parent
    callers = []
    for path in package.rglob("*.py"):
        module = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(module):
            if not isinstance(node, ast.Call):
                continue
            name = ast.unparse(node.func)
            if name.split(".")[-1] == "merge_into_base":
                callers.append(path.relative_to(package).as_posix())
            if path == package / "autopilot.py":
                assert name not in {"ops.merge", "ops.approve"}
    # ops.py implements the pre-existing, explicitly human-authorized CLI path.
    assert sorted(callers) == ["integration.py", "ops.py"]


@pytest.mark.parametrize("legacy", [False, True])
def test_resume_saved_review(scenario: Scenario, legacy: bool) -> None:
    s = scenario
    stop = threading.Event()

    def review_then_stop(config: Config, store: TaskStore, task_id: str, *,
                         abort: threading.Event) -> planner.PlannerReview:
        result = s.review(config, store, task_id, abort=abort)
        result.open_issues.append({"for": "C", "text": "Check parser."})
        stop.set()
        return result

    s.planner.review_task.side_effect = review_then_stop
    stopped = s.run(stop_event=stop)
    assert stopped.status == "stopped" and stopped.stop_reason == "stop_requested"
    assert s.env.store.load("A").state == State.AWAITING_REVIEW
    path = s.directory / "state.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    issues = saved["pending_planner"]["review"]["open_issues"]
    assert issues == [{"for": "C", "text": "Check parser."}]
    if legacy:
        del saved["pending_planner"]["review"]["open_issues"]
        path.write_text(json.dumps(saved), encoding="utf-8")
    resumed = s.run(mode="resume")
    assert resumed.status == "completed"
    event, = s.env.store.load("A").events.read({"review"})
    assert event.get("open_issues", []) == ([] if legacy else issues)
    assert resumed.counters["planner_calls"] == 2
    assert resumed.usage["planner_tokens"] == 24
    s.planner.review_task.assert_called_once()
    assert [e["step"] for e in s.env.store.load("A").events.read({"autopilot"})] == [
        "spec_written", "submitted", "reviewed", "merged"]


def test_no_merge_to_another_registered_branch(scenario: Scenario) -> None:
    s = scenario
    other = integration.create(s.env.config, "demo", "other", by="human")

    def take_over(config: Config, store: TaskStore, task_id: str, review: planner.PlannerReview,
                  **kwargs: Any) -> None:
        planner.apply_review(config, store, task_id, review, **kwargs)
        store.load(task_id).update(base_branch=other.branch)

    s.planner.apply_review = take_over
    s.stopped("integration_error:A")
    s.integration.merge_task.assert_not_called()


def test_reused_pid_lock(scenario: Scenario) -> None:
    s = scenario
    path = s.directory.parent.with_suffix(".lock")
    path.parent.mkdir(parents=True)
    path.write_text(str(os.getpid()), encoding="utf-8")
    created = autopilot.process_created(os.getpid())
    assert created is not None
    os.utime(path, (created - 10, created - 10))
    assert s.run().status == "completed"
    assert not path.exists()


@pytest.mark.parametrize("cut_before_merge", [False, True])
@pytest.mark.parametrize("use_merge_commit", [False, True])
def test_external_dependency_in_branch(scenario: Scenario, cut_before_merge: bool,
                                       use_merge_commit: bool) -> None:
    s = scenario
    repo = s.env.config.project("demo").repo
    dependency = s.env.store.create(parse_task(s.env.spec), "quick")
    plan(s.env, {"id": "A", "depends_on": [dependency.id]})
    base = git(["rev-parse", "HEAD"], repo).strip()
    if cut_before_merge:
        integration.create(s.env.config, "demo", "M1", by="autopilot")
    task_commit = git(["commit-tree", "HEAD^{tree}", "-p", base, "-m", "dependency"], repo).strip()
    git(["merge", "--no-ff", "-m", "merge dependency", task_commit], repo)
    if use_merge_commit:
        # The fallback is already in both branches. The recorded merge commit takes priority.
        dependency.update(state="merged", base_branch="main", commit=base,
                          merge_commit=git(["rev-parse", "HEAD"], repo).strip())
    else:
        dependency.update(state="merged", base_branch="main", commit=task_commit)
    if cut_before_merge:
        s.stopped(f"blocked:{dependency.id}")
        blocked = s.events.tail(2)[0]
        assert blocked["dependencies"] == [dependency.id] and "not in dev/m1" in blocked["message"]
        s.planner.write_spec.assert_not_called()
    else:
        assert s.run().status == "completed" and s.launches == ["A"]


@pytest.mark.parametrize("job,signal", [("spec", "file"), ("review", "event")])
def test_interrupt_running_planner(scenario: Scenario, job: str, signal: str) -> None:
    s = scenario
    stop_event = threading.Event()

    def interrupted(*args: Any, abort: threading.Event, **kwargs: Any) -> None:
        assert not abort.is_set()
        if signal == "file":
            (s.directory / "STOP").touch()
        else:
            stop_event.set()
        assert abort.wait(5), "stop did not reach the running planner job"
        raise planner.PlannerError("planner aborted", s.usage)

    method = s.planner.write_spec if job == "spec" else s.planner.review_task
    method.side_effect = interrupted
    result = s.run(stop_event=stop_event)
    assert result.status == "stopped" and result.stop_reason == "stop_requested"
    count = 1 if job == "spec" else 2
    assert result.usage["planner_tokens"] == 12 * count
    assert result.usage["planner_cost_usd"] == 0.125 * count
    assert not any(e["step"] == "error" for e in s.events.read())
