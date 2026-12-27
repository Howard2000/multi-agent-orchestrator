"""Milestone orchestration using the offline Git/pipeline sandbox."""

import ast
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest
import yaml

from orch import autopilot, integration, ops, planner, prepare, verified, worktree
from orch.config import (
    AntigravityConfig, CheckSpec, ClaudeCodeConfig, Config, PrepareSpec, Profile, ReviewerConfig, RoutingRule,
)
from orch.events import EventLog
from orch.proc import ProcResult
from orch.quota import block_worker, claude_failure, clear_worker, worker_block
from orch.states import State
from orch.store import TaskRecord, TaskStore
from orch.taskspec import parse_task
from orch.tray import NotificationTracker
from orch.workers import WorkerTurn
from orch.workers.claude_code import ClaudeCodeWorker
from orch.worktree import WorktreeError, create_worktree, git
from test_pipeline import PipelineEnv, pipeline_env, unstable_command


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
        self.integration = SimpleNamespace(create=integration.create, merge_task=Mock(side_effect=self.merge),
                                           verify_baseline=integration.verify_baseline)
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
               abort: threading.Event, **kwargs: Any) -> planner.PlannerReview:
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
        elif state == "dependency_change":
            record.transition(State.FAILED, reason=state)
        elif state in {"audit_violation", "over_budget"}:
            record.update(state="coding")
            record.transition(State.AWAITING_REVIEW, reason=state, over_budget=state == "over_budget")
        else:
            record.update(state=state)
        return 10

    def merge(self, config: Config, store: TaskStore, task_id: str, *, by: str,
              reuse: bool = False) -> integration.IntegrationResult:
        record = store.load(task_id)
        assert by == "autopilot" and record.meta["base_branch"] == "dev/m1"
        assert record.events.read({"review"})[-1]["verdict"] == "pass"
        record.update(merge_commit=git(["rev-parse", "refs/heads/dev/m1"], config.project("demo").repo).strip())
        record.transition(State.MERGED)
        record.events.append("merge", by=by, base="dev/m1")
        return integration.IntegrationResult(task_id, "dev/m1", "c", record.meta["merge_commit"], True, True, None, [])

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
    config = pipeline_env.config
    config.planner = replace(config.planner, executable=sys.executable)
    raw = yaml.safe_load(config.path.read_text(encoding="utf-8"))
    raw["planner"] = {"executable": sys.executable}
    config.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return Scenario(pipeline_env)


def change_restart_config(config: Config, setting: int | str) -> None:
    if setting == "invalid_config":
        config.path.write_text("version: [", encoding="utf-8")
        return
    raw = yaml.safe_load(config.path.read_text(encoding="utf-8"))
    if setting == "data_dir_changed":
        raw["server"]["data_dir"] = "other-data"
    elif setting == "missing_project":
        del raw["projects"]["demo"]
    else:
        raw["autopilot"] = {"auto_restart": setting}
    config.path.write_text(yaml.safe_dump(raw), encoding="utf-8")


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
        "started", "branch_ready", "baseline", "spec_written", "submitted", "reviewed", "merged",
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
])
def test_task_stops(scenario: Scenario, state: str, reason: str) -> None:
    scenario.states["A"] = state
    result = scenario.stopped(reason)
    assert not result.parked and result.counters["failures"] == 0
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
    result = s.run()
    assert result.status == "completed" and not result.parked
    assert result.counters["planner_calls"] == result.counters["tasks_merged"] == 1
    s.planner.write_spec.assert_not_called()
    reviewed, = [e for e in record.events.read({"autopilot"}) if e["step"] == "reviewed"]
    assert reviewed["over_budget"] is True


def independent_plan(s: Scenario) -> None:
    plan(s.env, {"id": "A"}, {"id": "B", "depends_on": ["A"]}, {"id": "C"},
         {"id": "D", "depends_on": ["B"]})


@pytest.mark.parametrize("reason", [
    "abandoned", "audit_violation", "worker_error", "dependency_change", "review_rounds",
    "integration_verify_failed", "integration_conflict", "dependency_merge",
])
def test_park_one_task(scenario: Scenario, reason: str) -> None:
    s = scenario
    independent_plan(s)
    if reason == "review_rounds":
        s.env.config.limits.max_review_rounds = 1
        s.verdicts = ["changes_requested", "changes_requested"]
    elif reason.startswith("integration_") or reason == "dependency_merge":
        def merge(config: Config, store: TaskStore, task_id: str, **kwargs: Any) -> integration.IntegrationResult:
            if task_id == "A":
                if reason != "dependency_merge":
                    store.load(task_id).transition(State.FAILED, reason=reason)
                return integration.IntegrationResult(task_id, "dev/m1", "c", None, False, False, reason, [])
            return s.merge(config, store, task_id, **kwargs)

        s.integration.merge_task.side_effect = merge
    else:
        s.states["A"] = "failed" if reason == "worker_error" else reason
    state = s.stopped("parked:A")
    assert state.parked == {"A": reason}
    assert state.counters["failures"] == int(reason not in {"abandoned", "dependency_merge"})
    assert state.submitted_ids == ["A", "C"] and state.counters["tasks_merged"] == 1
    assert s.env.store.load("C").state == State.MERGED
    assert not s.env.store.exists("B") and not s.env.store.exists("D")
    parked, = [e for e in s.events.read() if e["step"] == "parked"]
    assert parked["task_id"] == "A" and parked["reason"] == reason
    if reason == "audit_violation":
        assert not s.env.store.load("A").events.read({"review"})
        assert [c.args[2] for c in s.planner.review_task.call_args_list] == ["C"]
    calls = state.counters["planner_calls"]
    launches = s.launches.copy()
    unchanged = s.run(mode="resume")
    assert unchanged.stop_reason == "parked:A" and unchanged.parked == state.parked
    assert unchanged.counters["planner_calls"] == calls and s.launches == launches
    assert unchanged.counters["failures"] == state.counters["failures"]
    if reason == "review_rounds":
        s.env.config.limits.max_review_rounds = 2
        assert s.run(mode="resume").status == "completed"
        assert s.env.store.load("A").meta["review_rounds"] == 2


@pytest.mark.parametrize("action", ["coding", "awaiting_review"])
def test_resume_after_human_action(scenario: Scenario, action: str) -> None:
    s = scenario
    independent_plan(s)
    s.states["A"] = "failed"
    s.stopped("parked:A")
    s.env.store.load("A").update(worktree=str(s.env.root))
    s.states["A"] = action
    ops.reopen(s.env.config, s.env.store, "A", by="cli", launch=s.launch)

    def finish(seconds: float) -> None:
        assert action == "coding"
        s.env.store.load("A").transition(State.AWAITING_REVIEW)

    resumed = s.run(mode="resume", sleep=finish)
    assert resumed.status == "completed" and resumed.parked == {}
    assert resumed.counters["failures"] == 0 and resumed.submitted_ids == ["A", "C", "B", "D"]
    assert [c.args[2] for c in s.integration.merge_task.call_args_list] == ["C", "A", "B", "D"]


@pytest.mark.parametrize("limit,reason", [
    ("default", "max_failures:B,C,D"), (2, "max_failures:B,C"), (None, "parked:A,B,C,D"),
])
def test_failure_limit(scenario: Scenario, limit: int | str | None, reason: str) -> None:
    s = scenario
    plan(s.env, *({"id": i} for i in "ABCDE"))
    if limit != "default":
        s.env.config.autopilot.max_failures = limit
    s.states.update(A="abandoned", B="audit_violation", C="failed", D="dependency_change")
    result = s.stopped(reason)
    assert result.counters["failures"] == len(result.parked) - 1
    assert s.launches == list("ABCDE" if limit is None else "ABC" if limit == 2 else "ABCD")


def test_human_merge_releases_dependents_before_failure_limit(scenario: Scenario) -> None:
    s = scenario
    independent_plan(s)
    s.env.config.autopilot.max_failures = 2
    s.states["A"] = "failed"

    def merge(config: Config, store: TaskStore, task_id: str, **kwargs: Any) -> integration.IntegrationResult:
        if task_id == "C":
            # A person finished A while C was being integrated. Both are on
            # the parked list when the loop next checks the failure cap.
            commit = git(["rev-parse", "refs/heads/dev/m1"], config.project("demo").repo).strip()
            store.load("A").update(state="merged", integration_branch="dev/m1", merge_commit=commit)
            store.load("C").transition(State.FAILED, reason="integration_conflict")
            return integration.IntegrationResult(task_id, "dev/m1", "c", None, False, False,
                                                 "integration_conflict", [])
        return s.merge(config, store, task_id, **kwargs)

    s.integration.merge_task.side_effect = merge
    result = s.stopped("parked:C")
    assert result.parked == result.failed_ids == {"C": "integration_conflict"}
    assert result.counters["failures"] == 1
    assert s.launches == ["A", "C", "B", "D"]
    assert s.env.store.load("B").state == s.env.store.load("D").state == State.MERGED


def test_parked_summary_in_plan_order(scenario: Scenario) -> None:
    s = scenario
    plan(s.env, {"id": "C"}, {"id": "A", "start": "2026-01-01", "days": 1})
    s.states.update(A="failed", C="abandoned")
    s.stopped("parked:C,A")
    assert s.launches == ["A", "C"]


def test_unlimited_default_milestone(scenario: Scenario) -> None:
    plan(scenario.env, *({"id": f"T{i}"} for i in range(21)))
    state = scenario.run()
    assert state.status == "completed" and state.counters["tasks_merged"] == 21


def test_park_and_external_block(scenario: Scenario) -> None:
    s = scenario
    plan(s.env, {"id": "A", "depends_on": ["outside"]}, {"id": "B"}, {"id": "C"})
    s.states["B"] = "failed"
    state = s.stopped("blocked:outside")
    assert state.parked == {"B": "worker_error"} and s.launches == ["B", "C"]


def test_review_cycles(scenario: Scenario) -> None:
    scenario.env.config.limits.max_review_rounds = 2
    scenario.verdicts = ["changes_requested", "changes_requested", "pass"]
    assert scenario.run().status == "completed"
    assert scenario.env.store.load("A").meta["review_rounds"] == 2


def test_dependency_change_at_approval(scenario: Scenario) -> None:
    s = scenario
    independent_plan(s)

    def merge(config: Config, store: TaskStore, task_id: str, **kwargs: Any) -> integration.IntegrationResult:
        if task_id == "A":
            store.load("A").transition(State.FAILED, reason="dependency_change")
            raise ops.OpsError("dependency_change", 409)
        return s.merge(config, store, task_id, **kwargs)

    s.integration.merge_task.side_effect = merge
    assert s.stopped("parked:A").parked == {"A": "dependency_change"}
    assert s.launches == ["A", "C"] and s.env.store.load("C").state == State.MERGED


def test_integration_stops(scenario: Scenario) -> None:
    independent_plan(scenario)
    scenario.integration.merge_task.side_effect = integration.IntegrationError("unregistered branch")
    scenario.stopped("integration_error:A")
    assert scenario.events.tail(2)[0]["step"] == "error" and scenario.launches == ["A"]


@pytest.mark.parametrize("failure", ["integration_verify_failed", "integration_conflict"])
@pytest.mark.parametrize("problem", [False, True])
def test_real_merge_restore(scenario: Scenario, failure: str, problem: bool) -> None:
    s = scenario
    independent_plan(s)
    project = s.env.config.project("demo")
    entry = integration.create(s.env.config, "demo", "M1", by="autopilot")
    target = Path(entry.worktree)
    conflict = failure == "integration_conflict"
    for task_id in ("A", "C"):
        record = s.env.store.create(replace(parse_task(s.env.spec), id=task_id), "quick")
        wt = create_worktree(project.repo, project.worktree_root, task_id, entry.branch)
        record.update(state="awaiting_human", repo=str(wt.repo), worktree=str(wt.path), branch=wt.branch,
                      base_commit=wt.base_commit, base_branch=entry.branch)
        (wt.path / f"{task_id}.txt").write_text(task_id, encoding="utf-8")
        if conflict and task_id == "A":
            (wt.path / "answer.txt").write_bytes(b"task change\n")
        record.events.append("audit", round=record.round, violations=[])
        record.events.append("review", verdict="pass")
    s.integration.merge_task.side_effect = integration.merge_task
    if conflict:
        (target / "answer.txt").write_bytes(b"integration change\n")
        git(["commit", "-am", "other integration work"], target)
    else:
        command = '{python} -c "from pathlib import Path; assert not Path(\'A.txt\').exists()"'
        project.checks = [CheckSpec("unit", command)]
    pre = git(["rev-parse", "HEAD"], target).strip()
    def checked_git(args: list[str], cwd: Path, **kwargs: Any) -> str:
        if problem and cwd == target and args[:2] == ["switch", "--discard-changes"]:
            raise WorktreeError("demo attach failure")
        return git(args, cwd, **kwargs)

    with patch.object(integration, "git", checked_git):
        result = s.stopped("integration_error:A" if problem else "parked:A")
    a = s.env.store.load("A")
    assert a.state == State.FAILED and Path(a.meta["worktree"]).is_dir()
    assert "rollback_failed" not in a.events.read({"state"})[-1]
    if problem:
        assert not result.parked and s.env.store.load("C").state == State.AWAITING_HUMAN
        assert git(["rev-parse", entry.branch], project.repo).strip() == pre
        assert integration.get(s.env.config, project, entry.branch).busy
    else:
        assert result.parked == {"A": failure}
        assert (target / "C.txt").is_file() and not (target / "A.txt").exists()
        assert not ops._ancestor(project.repo, a.meta["commit"], f"refs/heads/{entry.branch}")
        assert s.env.store.load("C").state == State.MERGED


@pytest.mark.parametrize("pending,legacy", [(False, False), (True, False), (False, True)])
def test_saved_rollback_failure(scenario: Scenario, pending: bool, legacy: bool) -> None:
    s = scenario
    independent_plan(s)
    state = dead_run(s)
    record = s.env.store.create(replace(parse_task(s.env.spec), id="A"), "quick")
    record.update(state="failed", base_branch=state.branch)
    if legacy:
        failure = "integration_verify_failed"
        record.events.append("state", to="failed", reason=failure)
        record.events.append("error", reason=failure, message="could not roll back demo")
    else:
        failure = "integration_conflict"
        record.events.append("state", to="failed", reason=failure, rollback_failed=True)
    if pending:
        state.pending_action = "merged"
        state.current_task = "A"
        autopilot._write(s.directory, state)
    result = s.stopped(f"{failure}:A")
    assert not result.parked and not s.launches and not result.pending_action
    assert any(e.get("recovered") for e in s.events.read() if e["step"] == "merge_failed") == pending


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
    if name == "worker_token_budget":
        s.states["A"] = "over_budget"
    plan(s.env, {"id": "A"}, {"id": "B"})
    state = s.stopped("budget:" + name)
    assert state.counters["tasks_submitted"] == submitted
    assert state.counters["tasks_merged"] == merged
    assert s.events.tail(2)[0]["step"] == "budget"


@pytest.mark.parametrize("point", ["draft", "before_publish", "after_publish", "after_launch", "counted"])
def test_resume_submission_once(scenario: Scenario, point: str) -> None:
    s = scenario
    plan(s.env, {"id": "A"}, {"id": "B"})
    s.env.config.autopilot.max_tasks = 1
    if point == "draft":
        s.env.store.create(replace(parse_task(s.env.spec), id="A", source=None), "quick")
    elif point == "before_publish":
        with patch.object(TaskRecord, "transition", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
            s.run()
    elif point == "after_publish":
        with patch.object(ops, "schedule_submission", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
            s.run()
        assert s.env.store.load("A").state == State.QUEUED
        ops.schedule_now(s.env.config, s.env.store, launch=s.launch)
    else:
        with patch.object(autopilot._Loop, "finish_action", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
            s.run()
        if point == "counted":
            saved = autopilot.RunState(**autopilot._read(s.directory / "state.json"))
            saved.submitted_ids.append("A")
            saved.counters["tasks_submitted"] = 1
            autopilot._write(s.directory, saved)
    state = s.stopped("budget:max_tasks")
    assert s.launches == state.submitted_ids == ["A"]
    assert state.counters["tasks_submitted"] == state.counters["tasks_merged"] == 1
    assert state.usage["worker_tokens"] == 33 and state.usage["planner_tokens"] == 24
    assert not state.pending_action and not s.env.store.exists("B")
    assert not list(s.env.store.tasks_dir.glob(".submit-*"))
    assert len(s.env.store.load("A").events.read({"human"})) == 1


def test_raise_budget_on_resume(scenario: Scenario) -> None:
    s = scenario
    plan(s.env, {"id": "A"}, {"id": "B", "depends_on": ["A"]})
    s.env.config.autopilot.max_tasks = 1
    stopped = s.stopped("budget:max_tasks")
    s.env.config.autopilot.max_tasks = 2
    resumed = s.run(mode="resume")
    assert resumed.status == "completed" and s.launches == ["A", "B"]
    assert resumed.counters["tasks_submitted"] == resumed.counters["tasks_merged"] == 2
    assert resumed.usage["planner_tokens"] == 2 * stopped.usage["planner_tokens"]
    change, = [event for event in s.events.read() if event["step"] == "budgets"]
    assert change["old"] == stopped.budgets and change["new"] == resumed.budgets
    assert resumed.budgets["max_tasks"] == 2


@pytest.mark.parametrize("mode", ["start", "resume"])
@pytest.mark.parametrize("worker,reason", [("agy", "read-only"), ("codex", "planner_cost_budget_usd")])
def test_reviewer_preflight(scenario: Scenario, mode: str, worker: str, reason: str) -> None:
    s = scenario
    config = s.env.config
    if mode == "resume":
        stop = threading.Event()
        stop.set()
        assert s.run(stop_event=stop).stop_reason == "stop_requested"
    if worker == "codex":
        config.autopilot.planner_cost_budget_usd = 1.0
    config.workers["agy"] = AntigravityConfig("agy", sys.executable)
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
    config.workers["claude"] = ClaudeCodeConfig("claude", sys.executable, [])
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


@pytest.mark.parametrize("worker", [False, True], ids=["planner", "worker"])
@pytest.mark.parametrize("case,reason,calls", [
    ("tokens", "budget:planner_token_budget", 1),
    ("cost", "budget:planner_cost_budget_usd", 1),
    ("unpriced", "planner_error:T1", 1),
    ("partial", "planner_error:T1", 2),
])
def test_invalid_review_retry_budget(scenario: Scenario, worker: bool, case: str, reason: str, calls: int) -> None:
    record = prepare_review(scenario)
    config = scenario.env.config
    config.autopilot.planner_token_budget = 12 if case == "tokens" else 100
    config.autopilot.planner_cost_budget_usd = 0.125 if case == "cost" else 1.0
    first = WorkerTurn(session_id="demo", exit_code=0, final_message="invalid", tokens_in=8,
                       tokens_cached_in=0, tokens_out=4, tokens_reasoning_out=0, duration_s=1,
                       timed_out=False, aborted=False, errors=[], ok=True,
                       cost_usd=None if case == "unpriced" else 0.125)
    second = replace(first, final_message=json.dumps(dict(verdict="pass", comments="", notes="ok")), cost_usd=None)
    turns = iter([first, second])

    def stream(*args: Any, **kwargs: Any) -> ProcResult:
        turn = next(turns)
        kwargs["on_stdout_line"](json.dumps({
            "type": "result", "subtype": "success", "result": turn.final_message,
            "usage": {"input_tokens": turn.tokens_in, "output_tokens": turn.tokens_out},
            "total_cost_usd": turn.cost_usd, "session_id": turn.session_id,
        }))
        return ProcResult(0, False, False, 1)

    if worker:
        config.workers["claude"] = ClaudeCodeConfig("claude", sys.executable, [])
        config.profiles["review"] = Profile("review", "demo", "high", "claude")
        config.roles.reviewer = ReviewerConfig("review")
        adapter = patch.object(ClaudeCodeWorker, "run_turn", side_effect=turns)
    else:
        adapter = patch.object(planner, "run_streaming", side_effect=stream)
    with adapter as paid:
        state = scenario.stopped(reason)
    assert paid.call_count == calls and state.counters["planner_calls"] == 1
    assert state.usage["planner_tokens"] == 12 * calls
    assert state.usage["planner_cost_usd"] == (first.cost_usd or 0)
    assert scenario.env.store.load(record.id).state == State.AWAITING_REVIEW
    event, = record.events.read({"planner"})
    if case in {"unpriced", "partial"}:
        assert state.usage["unpriced_planner_calls"] == 1 and event["cost_usd"] is None
        assert "returned no cost" in scenario.events.tail(2)[0]["message"]
        if case == "partial":
            assert event["partial_cost_usd"] == 0.125
    else:
        assert not event["ok"] and scenario.events.tail(2)[0]["step"] == "budget"


def test_unpriced_spec_stops_before_publication(scenario: Scenario) -> None:
    s = scenario
    s.env.config.autopilot.planner_cost_budget_usd = 1.0
    s.usage = replace(s.usage, cost_usd=None)
    state = s.stopped("planner_error:A")
    assert state.counters["planner_calls"] == 1 and state.usage["planner_tokens"] == 12
    assert state.usage["unpriced_planner_calls"] == 1 and not s.launches
    assert not planner.spec_path(s.env.config, "demo", "A").exists()


def test_unpriced_retry_keeps_known_cost(scenario: Scenario) -> None:
    record = prepare_review(scenario)
    config = scenario.env.config
    config.workers["claude"] = ClaudeCodeConfig("claude", sys.executable, [])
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
    env.config.codex.env["FAKE_CODEX_QUOTA_MESSAGE"] = "429 try again in 2 hours"
    env.config.limits.quota_max_wait_h = 1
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


def test_full_window_waits_before_review(scenario: Scenario) -> None:
    s = scenario
    record = prepare_review(s)
    config = s.env.config
    config.roles.reviewer = ReviewerConfig("deep")
    reset = datetime.now().astimezone().replace(microsecond=0) + timedelta(minutes=10)
    config.codex.env.update(FAKE_CODEX_MODE="review-pass", FAKE_CODEX_RATE_LIMITS=json.dumps({
        "primary": {"usedPercent": 100, "windowDurationMins": 180, "resetsAt": int(reset.timestamp())},
    }))

    def renew(seconds: float) -> None:
        assert len(s.env.history()) == 1
        assert seconds == pytest.approx(600 + config.limits.quota_margin_s, abs=15)
        assert clear_worker(config.server.data_dir, "codex")
        config.codex.env.pop("FAKE_CODEX_RATE_LIMITS")

    state = s.run(sleep=renew)
    assert state.status == "completed" and len(s.env.history()) == 2
    assert [event["ok"] for event in record.events.read({"planner"})] == [False, True]
    wait, = [event for event in s.events.read() if event["step"] == "waiting"]
    assert wait["reason"] == "quota"
    assert wait["until"] == (reset + timedelta(seconds=config.limits.quota_margin_s)).isoformat()


def test_long_worker_block_stops_before_submission(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    config.workers["toy"] = replace(config.codex, name="toy")
    config.profiles["toy"] = Profile("toy", "demo", "low", "toy")
    config.routing.rules = [RoutingRule(["demo"], "toy")]
    path = planner.spec_path(config, "demo", "A")
    path.parent.mkdir(parents=True)
    path.write_text("---\nid: A\nproject: demo\ntitle: demo\ntags: [demo]\n---\nWork.\n", encoding="utf-8")
    until = datetime.now().astimezone() + timedelta(days=4)
    block_worker(config.server.data_dir, "toy", until, "secondary window", "demo")
    state = s.stopped("worker_quota:toy")
    assert not s.launches and not s.env.store.exists("A") and state.counters["tasks_submitted"] == 0
    assert until.isoformat() in s.events.tail(1)[0]["message"]
    # Expire the shared block so both Autopilot and the scheduler see the reset.
    assert clear_worker(config.server.data_dir, "toy", expired_at=until)
    resumed = s.run(mode="resume")
    assert resumed.status == "completed" and s.launches == ["A"]


def test_full_weekly_window_stops_before_first_submission(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    reset = datetime.now().astimezone().replace(microsecond=0) + timedelta(days=4)
    until = reset + timedelta(seconds=config.limits.quota_margin_s)
    config.codex.env["FAKE_CODEX_RATE_LIMITS"] = json.dumps({
        "secondary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": int(reset.timestamp())},
    })
    assert worker_block(config.server.data_dir, "codex", datetime.now().astimezone()) is None
    state = s.stopped("worker_quota:codex")
    assert not s.launches and not s.env.store.exists("A") and state.counters["tasks_submitted"] == 0
    message = s.events.tail(1)[0]["message"]
    assert reset.isoformat() in message and until.isoformat() in message
    block = worker_block(config.server.data_dir, "codex", datetime.now().astimezone())
    assert block and block.until == until and block.task == "A"

    assert clear_worker(config.server.data_dir, "codex", expired_at=until)
    config.codex.env["FAKE_CODEX_RATE_LIMITS"] = '{"secondary":{"usedPercent":0}}'
    resumed = s.run(mode="resume")
    assert resumed.status == "completed" and s.launches == ["A"]


def test_abort_during_submission_quota_check(scenario: Scenario) -> None:
    def cancel(*, abort: threading.Event) -> None:
        abort.set()

    with patch("orch.workers.codex.CodexWorker.remaining_quota", side_effect=cancel):
        state = scenario.stopped("stop_requested")
    assert not scenario.launches and not scenario.env.store.exists("A")
    assert state.counters["tasks_submitted"] == 0


def test_short_window_allows_submission(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    reset = datetime.now().astimezone() + timedelta(minutes=15)
    config.codex.env["FAKE_CODEX_RATE_LIMITS"] = json.dumps({
        "primary": {"usedPercent": 100, "windowDurationMins": 240, "resetsAt": int(reset.timestamp())},
    })

    def renew(seconds: float) -> None:
        assert not s.launches and s.env.store.load("A").state == State.QUEUED
        assert clear_worker(config.server.data_dir, "codex")
        config.codex.env.pop("FAKE_CODEX_RATE_LIMITS")

    state = s.run(sleep=renew)
    assert state.status == "completed" and s.launches == ["A"] and state.submitted_ids == ["A"]


def test_blocked_dependency(scenario: Scenario) -> None:
    plan(scenario.env, {"id": "A", "depends_on": ["outside"]})
    scenario.stopped("blocked:outside")
    scenario.planner.write_spec.assert_not_called()
    assert scenario.events.tail(2)[0]["dependencies"] == ["outside"]


@pytest.mark.parametrize("state", ["coding", "checking", "review_passed"])
def test_scheduler_recovers_without_server(scenario: Scenario, state: str) -> None:
    s = scenario
    s.states["A"] = state
    s.env.config.limits.auto_recover_driver = 1
    waited = False

    def poll(seconds: float) -> None:
        nonlocal waited
        assert not waited
        waited = True
        record = s.env.store.load("A")
        record.update(worktree=str(s.env.root), pid=None)
        if state == "review_passed":
            record.events.append("review", verdict="pass")
        s.states["A"] = "awaiting_review"

    result = s.run(sleep=poll)
    assert result.status == "completed" and waited
    record = s.env.store.load("A")
    assert record.state == State.MERGED
    assert result.submitted_ids == ["A"]
    if state == "review_passed":
        assert s.launches == ["A"]
        s.planner.review_task.assert_not_called()
    else:
        assert s.launches == ["A", "A"]
        assert record.meta["driver_recoveries"] == 1
        assert record.events.read({"error"})[-1]["reason"] == "driver_died"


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

    with patch.object(autopilot, "driver_alive", return_value=True):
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
    merged = [e for e in s.events.read() if e["step"] == "merged"]
    assert [(e["task_id"], e["commit"]) for e in merged] == [
        (i, s.env.store.load(i).meta["merge_commit"]) for i in ("A", "B")]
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
                         abort: threading.Event, **kwargs: Any) -> planner.PlannerReview:
        result = s.review(config, store, task_id, abort=abort)
        result.open_issues.append({"for": "C", "text": "Check parser."})
        store.load(task_id).events.append("pack", role="worker", carried=[
            {"from": "B", "for": "A", "text": "Check parser.", "id": "B#1", "hash": "476629003b1ff3fc"}])
        result.carried.append(dict(id="B#1", status="resolved", reason="Checked"))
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
        del saved["pending_planner"]["review"]["carried"]
        path.write_text(json.dumps(saved), encoding="utf-8")
    resumed = s.run(mode="resume")
    assert resumed.status == "completed"
    event, = s.env.store.load("A").events.read({"review"})
    assert event.get("open_issues", []) == ([] if legacy else issues)
    assert event.get("carried", []) == ([] if legacy else [
        dict(id="B#1", status="resolved", reason="Checked", hash="476629003b1ff3fc")])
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


@pytest.mark.parametrize("fields", [
    dict(manual=True), dict(merged_via="detected"), dict(merge_skipped="already merged"),
    dict(merge_skipped="already merged", merged_via="squash"),
])
def test_mark_merged_after_base_advanced(scenario: Scenario, fields: dict) -> None:
    env = scenario.env
    repo = env.config.project("demo").repo
    task = env.store.create(parse_task(env.spec), "quick")
    plan(env, {"id": task.id}, {"id": "A", "depends_on": [task.id]})
    git(["commit", "--allow-empty", "-m", "finished task"], repo)
    entry = integration.create(env.config, "demo", "M1", by="autopilot")
    git(["commit", "--allow-empty", "-m", "later work"], repo)
    task.update(state="merged", **fields, base_branch="main", commit=entry.base_commit,
                merge_commit=git(["rev-parse", "HEAD"], repo).strip())
    assert scenario.run().status == "completed" and scenario.launches == ["A"]


@pytest.mark.parametrize("cut_before_merge", [False, True])
@pytest.mark.parametrize("use_merge_commit", [False, True])
@pytest.mark.parametrize("in_milestone", [False, True])
def test_dependency_in_branch(scenario: Scenario, cut_before_merge: bool,
                              use_merge_commit: bool, in_milestone: bool) -> None:
    s = scenario
    repo = s.env.config.project("demo").repo
    dependency = s.env.store.create(parse_task(s.env.spec), "quick")
    items = [{"id": dependency.id}] if in_milestone else []
    plan(s.env, *items, {"id": "A", "depends_on": [dependency.id]})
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
    if cut_before_merge and in_milestone:
        s.stopped(f"foreign_state:{dependency.id}")
        commit = dependency.meta.get("merge_commit") or task_commit
        assert f"dev/m1 does not contain commit {commit}" in s.events.tail(1)[0]["message"]
        s.planner.write_spec.assert_not_called()
    elif cut_before_merge:
        s.stopped(f"blocked:{dependency.id}")
        blocked = s.events.tail(2)[0]
        assert blocked["dependencies"] == [dependency.id] and "not in dev/m1" in blocked["message"]
        s.planner.write_spec.assert_not_called()
    else:
        assert s.run().status == "completed" and s.launches == ["A"]
        assert not s.integration.merge_task.call_args.kwargs["reuse"]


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


def test_preflight_requires_attr_source_only_for_prepare(scenario: Scenario) -> None:
    config = scenario.env.config
    with patch.object(autopilot.doctor, "git", side_effect=WorktreeError("unknown option")) as git_probe:
        autopilot._prepare(config, "demo", "M1", "start")
        git_probe.assert_not_called()
        config.project("demo").prepare = [PrepareSpec("demo")]
        with pytest.raises(autopilot.AutopilotError, match="prepare requires Git.*--attr-source"):
            autopilot._prepare(config, "demo", "M1", "start")
        git_probe.assert_called_once()


@pytest.mark.parametrize("resume", [False, True])
def test_preflight_reports_all_errors_without_starting(scenario: Scenario, resume: bool) -> None:
    s = scenario
    env, config = s.env, s.env.config
    if resume:
        stop = threading.Event()
        stop.set()
        assert s.run(stop_event=stop).stop_reason == "stop_requested"
        (s.directory / "STOP").touch()
    before = {p: p.read_bytes() for p in s.directory.glob("*") if p.is_file()}
    for name in ("coding", "review", "unused"):
        executable = "missing-coding" if name == "coding" else str(env.root / f"missing-{name}")
        config.workers[name] = ClaudeCodeConfig(name, executable, [], env={"PATH": str(env.root)})
        config.profiles[name] = Profile(name, "demo", "high", name)
    config.routing.default = "coding"
    config.roles.reviewer = ReviewerConfig("review")
    config.planner = replace(config.planner, executable="missing-planner", env={"PATH": str(env.root)})
    config.codex.env["FAKE_CODEX_PREFLIGHT_FAIL"] = "1"
    config.codex.sandbox_repair_hint = "Repair the demo sandbox"
    with patch.object(autopilot, "subprocess") as processes, pytest.raises(autopilot.AutopilotError) as problem:
        autopilot.launch_background(config, "demo", "M1", resume=resume)
    processes.Popen.assert_not_called()
    message = str(problem.value)
    for text in ("workers.coding.executable", "missing-coding not found on PATH", "roles.reviewer.profile",
                 "workers.review.executable", "missing-review", "workers.codex.wrapper", str(config.codex.wrapper),
                 "Repair the demo sandbox", "planner.executable", "missing-planner not found on PATH"):
        assert text in message
    assert "unused" not in message and not s.launches
    assert before == {p: p.read_bytes() for p in s.directory.glob("*") if p.is_file()}
    assert not (env.store.tasks_dir / "A").exists()
    assert not integration.list_branches(config)
    assert not git(["branch", "--list", "dev/m1"], config.project("demo").repo)


@pytest.mark.parametrize("header", ["profile: selected", "tags: [demo]"])
def test_preflight_resolves_spec_and_skips_unused_workers(scenario: Scenario, header: str) -> None:
    s = scenario
    config = s.env.config
    for name in ("unused", "selected"):
        config.workers[name] = ClaudeCodeConfig(name, str(s.env.root / f"missing-{name}"), [])
        config.profiles[name] = Profile(name, "demo", "low", name)
    config.routing.default = "unused"
    config.routing.rules = [RoutingRule(["demo"], "selected")]
    config.routing.ladder = []
    config.planner = replace(config.planner, executable=str(s.env.root / "missing-planner"))
    config.roles.reviewer = ReviewerConfig("deep")
    path = planner.spec_path(config, "demo", "A")
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nid: A\nproject: demo\ntitle: demo\n{header}\n---\n", encoding="utf-8")
    plan(s.env, {"id": "A"}, {"id": "T1"})
    done = s.env.store.create(parse_task(s.env.spec), "unused")
    done.update(state="merged", base_branch="dev/m1")
    with pytest.raises(autopilot.AutopilotError, match="missing-selected") as problem:
        s.run()
    assert "unused" not in str(problem.value) and "missing-planner" not in str(problem.value)
    config.workers["selected"].executable = sys.executable
    block_worker(config.server.data_dir, "selected", datetime.now().astimezone() + timedelta(hours=1), "quota", "A")
    stop = threading.Event()
    stop.set()
    assert s.run(stop_event=stop).stop_reason == "stop_requested"


def test_planner_needed_for_review_even_with_spec(scenario: Scenario) -> None:
    config = scenario.env.config
    path = planner.spec_path(config, "demo", "A")
    path.parent.mkdir(parents=True)
    path.write_text("---\nid: A\nproject: demo\ntitle: demo\n---\n", encoding="utf-8")
    config.planner = replace(config.planner, executable=str(scenario.env.root / "missing-planner"))
    with pytest.raises(autopilot.AutopilotError, match="planner.executable"):
        scenario.run()
    assert not scenario.directory.exists()


def test_baseline_and_unchanged_resume(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    project = config.project("demo")
    project.prepare = [PrepareSpec('{python} -c "print(123)"', inputs=["answer.txt"])]
    project.checks = [CheckSpec("unit", '{python} -c "print(456)"', exclusive=True),
                      CheckSpec("optional", s.env.command, run="requested")]
    plan(s.env, {"id": "A", "depends_on": ["outside"]})
    s.stopped("blocked:outside")
    entry, = integration.list_branches(config)
    target = Path(entry.worktree)
    assert prepare.stamp_path(target).is_file()
    tree = git(["rev-parse", "HEAD^{tree}"], target).strip()
    record = verified.find(config.server.data_dir, "demo", tree, project.check_list(),
                           prepare.digest(project.prepare, target))
    assert record and record.source == "baseline"
    event, = [e for e in s.events.read() if e["step"] == "baseline"]
    assert event["ok"] and event["check"] == "unit" and event["reused_from"] is None
    assert "456" in Path(event["log"]).read_text(encoding="utf-8")
    with patch.object(integration.runner, "run_check") as run_check, patch.object(prepare, "run") as install:
        assert s.run(mode="resume").stop_reason == "blocked:outside"
        run_check.assert_not_called()
        install.assert_not_called()
    reused = s.events.tail(3)[0]
    assert reused["step"] == "baseline" and reused["ok"] and reused["reused_from"]["ts"] == record.ts


def test_baseline_reuses_existing_task(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    project = config.project("demo")
    project.checks = [CheckSpec("unit", s.env.command)]
    tree = git(["rev-parse", "HEAD^{tree}"], project.repo).strip()
    verified.write(config.server.data_dir, "demo", tree, project.check_list(), prepare.digest([], project.repo),
                   task="T1", round=2, source="task")
    with patch.object(integration.runner, "run_check", wraps=integration.runner.run_check) as run_check:
        s.stopped("final_check_failed:unit")
        run_check.assert_called_once()
    assert not integration.list_branches(config)[0].checked
    event, = [e for e in s.events.read() if e["step"] == "baseline"]
    assert event["ok"] and event["reused_from"]["task"] == "T1"


@pytest.mark.parametrize("check", ["unit", "prepare"])
def test_baseline_failure(scenario: Scenario, check: str) -> None:
    s = scenario
    project = s.env.config.project("demo")
    if check == "prepare":
        project.prepare = [PrepareSpec(s.env.command)]
    else:
        project.checks = [CheckSpec(check, s.env.command)]
    state = s.stopped(f"baseline_failed:{check}")
    assert state.counters["tasks_submitted"] == 0 and not s.launches
    s.planner.write_spec.assert_not_called()
    assert not s.env.store.exists("A")
    entry, = integration.list_branches(s.env.config)
    assert git(["rev-parse", "HEAD"], Path(entry.worktree)).strip() == entry.base_commit
    event = s.events.tail(2)[0]
    assert event["step"] == "baseline" and not event["ok"] and event["check"] == check
    assert Path(event["log"]).is_file() and not (s.env.config.server.data_dir / "verified").exists()


def test_flaky_baseline_cannot_be_reused(scenario: Scenario) -> None:
    s = scenario
    s.env.config.project("demo").checks = [CheckSpec("unit", unstable_command(s.env, 1), retry=1)]
    assert s.run().status == "completed"
    event, = [e for e in s.events.read() if e["step"] == "baseline"]
    assert event["ok"] and event["flaky"] and event["log"].endswith(".retry.log")
    assert not (s.env.config.server.data_dir / "verified").exists()


def test_stop_during_baseline(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    project = config.project("demo")
    project.checks = [CheckSpec("unit", s.env.command, retry=1, exclusive=True)]
    observed = []

    def interrupt(spec: CheckSpec, target: Path, log: Path, *, abort: threading.Event, **kwargs: Any) -> None:
        assert (config.server.data_dir / "integration" / "demo.dev-m1.lock").exists()
        assert autopilot.stop(config, "demo") == s.directory
        observed.append(abort.wait(5))
        raise RuntimeError("interrupted")

    with patch.object(integration.runner, "run_check", interrupt):
        s.stopped("stop_requested")
    assert observed == [True] and not s.launches
    assert not (config.server.data_dir / "verified").exists()
    assert not s.events.tail(2)[0]["ok"]


def test_unavailable_retries_account_all_attempts(scenario: Scenario) -> None:
    s = scenario
    limits = s.env.config.limits
    limits.unavailable_retries = 2
    limits.unavailable_backoff_s = [30, 90]
    message = "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)"
    kind, _, _ = claude_failure([message], s.env.root / "demo.stderr")
    assert kind == "unavailable"
    offline = planner.PlannerError(message, s.usage, kind=kind)
    busy = planner.PlannerError("overloaded", s.usage, kind="unavailable")
    s.planner.review_task.side_effect = [offline, busy, planner.PlannerReview("pass", "", "ok", s.usage)]
    waits = []

    def sleep(seconds: float) -> None:
        run, = autopilot.list_runs(s.env.config)
        assert run["waiting"]["attempt"] == len(waits) + 1
        assert run["waiting"]["reason"] == "unavailable"
        waits.append(seconds)

    state = s.run(sleep=sleep)
    assert waits == pytest.approx([30, 90], abs=3)
    assert state.status == "completed" and state.waiting is None
    assert state.counters["planner_calls"] == 4
    assert state.usage["planner_tokens"] == 48 and state.usage["planner_cost_usd"] == 0.5
    assert [e["attempt"] for e in s.events.read() if e["step"] == "waiting"] == [1, 2]


@pytest.mark.parametrize("budget", [12, 100])
def test_unavailable_stops_at_budget_or_retry_limit(scenario: Scenario, budget: int) -> None:
    s = scenario
    s.env.config.autopilot.planner_token_budget = budget
    s.env.config.limits.unavailable_retries = 1
    s.env.config.limits.unavailable_backoff_s = [60]
    s.planner.write_spec.side_effect = planner.PlannerError("busy", s.usage, kind="unavailable")
    sleep = Mock()
    state = s.run(sleep=sleep)
    assert state.stop_reason == ("budget:planner_token_budget" if budget == 12 else "planner_error:A")
    assert sleep.call_count == (0 if budget == 12 else 1)
    assert state.usage["planner_tokens"] == 12 * (sleep.call_count + 1)
    assert not s.launches


def test_past_quota_reset_retries_once_then_reserves_default_wait(scenario: Scenario) -> None:
    s = scenario
    limits = s.env.config.limits
    limits.quota_margin_s = 60
    limits.quota_default_wait_min = 40
    limits.quota_max_wait_h = 1
    reset = datetime.now().astimezone() - timedelta(minutes=2)
    s.planner.review_task.side_effect = [planner.ReviewerQuotaError("quota", s.usage, reset_at=reset) for _ in range(3)]
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        assert s.planner.review_task.call_count == 2
        waits.append(seconds)

    state = s.run(sleep=sleep)
    assert waits == pytest.approx([2400], abs=3)
    assert state.quota_wait_s == 2400 and state.stop_reason == "reviewer_quota:A"
    assert s.planner.review_task.call_count == 3


def test_quota_deadlines_and_cumulative_limit(scenario: Scenario) -> None:
    s = scenario
    limits = s.env.config.limits
    limits.quota_margin_s = 15
    limits.quota_default_wait_min = 30
    limits.quota_max_wait_h = 1
    reset = datetime.now().astimezone() + timedelta(minutes=10)
    quota = planner.ReviewerQuotaError("quota", s.usage)
    s.planner.review_task.side_effect = [planner.ReviewerQuotaError("quota", s.usage, reset_at=reset), quota, quota]
    waits: list[float] = []
    state = s.run(sleep=waits.append)
    assert state.stop_reason == "reviewer_quota:A" and state.waiting is None
    assert waits == pytest.approx([615, 1800], abs=15)
    assert state.quota_wait_s == pytest.approx(sum(waits), abs=3)
    assert state.usage["planner_tokens"] == 48
    first, second = [e for e in s.events.read() if e["step"] == "waiting"]
    assert first["until"] == (reset + timedelta(seconds=15)).isoformat()
    assert second["reason"] == "quota" and second["attempt"] == 2


@pytest.mark.parametrize("automatic", [False, True])
def test_continue_quota_wait(scenario: Scenario, automatic: bool) -> None:
    s = scenario
    config = s.env.config
    config.limits.quota_default_wait_min = 30
    s.planner.review_task.side_effect = [planner.ReviewerQuotaError("quota", s.usage),
                                         planner.PlannerReview("pass", "", "ok", s.usage)]

    def stop_wait(seconds: float) -> None:
        assert seconds > 0
        autopilot.stop(config, "demo")

    stopped = s.run(sleep=stop_wait)
    assert stopped.stop_reason == "stop_requested" and stopped.waiting
    assert stopped.waiting["attempt"] == 1 and stopped.quota_wait_s == 1800
    if automatic:
        # Restore the running snapshot as if the process had died mid-wait.
        (s.directory / "STOP").unlink()
        autopilot._write(s.directory, replace(stopped, status="running", pid=0, stop_reason=None))
        with patch.object(autopilot, "subprocess") as processes:
            processes.Popen.return_value.pid = os.getpid()
            autopilot.restart_dead_runs(config)
            processes.Popen.assert_called_once()

    def continue_wait(seconds: float) -> None:
        run, = autopilot.list_runs(config)
        assert run["waiting"] == stopped.waiting and 0 < seconds <= 1800
        assert run["restarts"] == int(automatic)

    resumed = s.run(mode="handoff" if automatic else "resume", sleep=continue_wait)
    assert resumed.status == "completed" and resumed.restarts == 0
    if automatic:
        assert resumed.quota_wait_s == 1800
    else:
        assert 0 < resumed.quota_wait_s < 1800
    assert resumed.waiting is None
    assert [e["step"] for e in s.events.read()].count("waiting") == 1


def dead_run(s: Scenario) -> autopilot.RunState:
    directory, state, _ = autopilot._prepare(s.env.config, "demo", "M1", "start")
    state.pid = 0
    state.counters["failures"] = 1
    state.usage["planner_tokens"] = 25
    autopilot._write(directory, state)
    return state


@pytest.mark.parametrize("pending", [False, True])
def test_restart_with_parked_task(scenario: Scenario, pending: bool) -> None:
    s = scenario
    s.states["A"] = "failed"
    stopped = s.stopped("parked:A")
    independent_plan(s)
    if pending:
        # The process died after the integration transaction but before parking.
        s.env.store.load("A").events.append("state", to="failed", reason="integration_conflict")
        stopped.pending_action = "merged"
        stopped.current_task = "A"
        stopped.parked.clear()
        stopped.failed_ids.clear()
        stopped.counters["failures"] = 0
        stopped.waiting = dict(reason="unavailable", attempt=1, until="2099-01-01T00:00:00Z")
        stopped.unavailable_attempts = 1
        s.events.append("autopilot", step="resumed")
    autopilot._write(s.directory, replace(stopped, status="running", pid=0, stop_reason=None))
    with patch.object(autopilot, "subprocess") as processes:
        processes.Popen.return_value.pid = os.getpid()
        autopilot.restart_dead_runs(s.env.config)
        processes.Popen.assert_called_once()
    result = s.run(mode="handoff")
    assert result.stop_reason == "parked:A" and s.launches == ["A", "C"]
    assert result.parked == {"A": "integration_conflict" if pending else "worker_error"}
    assert result.counters["failures"] == 1 and result.counters["tasks_merged"] == 1
    assert not result.waiting and not result.unavailable_attempts
    steps = [e["step"] for e in s.events.read()]
    assert steps[steps.index("auto_restarted"):].count("parked") == int(pending)


def test_restart_parking_does_not_reset_restart_limit(scenario: Scenario) -> None:
    s = scenario
    dead_run(s)
    s.states["A"] = "failed"
    with patch.object(autopilot, "subprocess") as processes:
        processes.Popen.return_value.pid = os.getpid()
        autopilot.restart_dead_runs(s.env.config)
    result = s.run(mode="handoff")
    assert result.stop_reason == "parked:A" and result.restarts == 1


def test_restart_once_and_manual_resume_legacy(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    state = dead_run(s)
    data = asdict(state)
    state.budgets.update(max_tasks=20, max_failures=1)
    data["budgets"] = state.budgets
    for key in ("waiting", "restarts", "quota_wait_s", "unavailable_attempts", "parked", "parked_reviews"):
        del data[key]
    (s.directory / "state.json").write_text(json.dumps(data), encoding="utf-8")
    config.autopilot.planner_token_budget = 100
    with patch.object(autopilot, "subprocess") as processes:
        processes.Popen.return_value.pid = 0
        autopilot.restart_dead_runs(config)
        autopilot.restart_dead_runs(config)
        processes.Popen.assert_called_once()
        run, = autopilot.list_runs(config)
        assert run["dead"] and run["restart_status"] == "limit" and run["restarts"] == 1
        assert run["budgets"] == state.budgets and "auto_restart" not in state.budgets
        assert run["usage"] == state.usage and run["counters"] == state.counters
        assert run["started"] == state.started and run["milestone"] == "M1"
        assert s.events.tail(1)[0]["step"] == "auto_restarted"
        _, resumed = autopilot.launch_background(config, "demo", "M1", resume=True)
        assert resumed.restarts == 0 and resumed.parked == {}
        assert resumed.usage == state.usage and resumed.counters == state.counters
        assert resumed.budgets["planner_token_budget"] == 100
        assert resumed.budgets["max_tasks"] is None and resumed.budgets["max_failures"] == 3
        change, = [event for event in s.events.read() if event["step"] == "budgets"]
        assert change["old"] == state.budgets and change["new"] == resumed.budgets


def test_restart_again_after_merge(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    dead_run(s)
    with patch.object(autopilot, "subprocess") as processes:
        processes.Popen.return_value.pid = os.getpid()
        autopilot.restart_dead_runs(config)
    completed = s.run(mode="handoff")
    assert completed.status == "completed" and completed.counters["tasks_merged"] == 1
    assert completed.restarts == 0
    autopilot._write(s.directory, replace(completed, status="running", pid=0, stop_reason=None))
    with patch.object(autopilot, "subprocess") as processes:
        processes.Popen.return_value.pid = os.getpid()
        autopilot.restart_dead_runs(config)
        processes.Popen.assert_called_once()


@pytest.mark.parametrize("reason", ["quota", "expired", "unavailable", None])
def test_person_resets_quota_reservation(scenario: Scenario, reason: str | None) -> None:
    s = scenario
    state = dead_run(s)
    state.quota_wait_s = 86400
    if reason:
        deadline = datetime.now().astimezone() + timedelta(seconds=-60 if reason == "expired" else 600)
        state.waiting = dict(reason="quota" if reason == "expired" else reason, attempt=2, until=deadline.isoformat())
    autopilot._write(s.directory, state)
    with patch.object(autopilot, "_preflight"):
        for mode in ("resume", "auto", "restart"):
            _, resumed, _ = autopilot._prepare(s.env.config, "demo", "M1", mode)
            assert resumed.waiting == state.waiting
            if mode == "restart":
                assert resumed.quota_wait_s == 86400
            elif reason == "quota":
                assert resumed.quota_wait_s == pytest.approx(600, abs=5)
            else:
                assert resumed.quota_wait_s == 0


def test_restart_exclusions(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    state = dead_run(s)
    with patch.object(autopilot, "launch_background") as launch:
        for status in ("stopping", "stopped", "completed"):
            autopilot._write(s.directory, replace(state, status=status))
            autopilot.restart_dead_runs(config)
        pid = os.getpid()
        autopilot._write(s.directory, replace(state, pid=pid, pid_created=autopilot.process_created(pid)))
        autopilot.restart_dead_runs(config)
        autopilot._write(s.directory, state)
        (s.directory / "STOP").touch()
        autopilot.restart_dead_runs(config)
        (s.directory / "STOP").unlink()
        change_restart_config(config, 0)
        autopilot.restart_dead_runs(config)
        launch.assert_not_called()


def test_restart_concurrent_servers(scenario: Scenario) -> None:
    config = scenario.env.config
    dead_run(scenario)
    change_restart_config(config, 2)
    ready = threading.Barrier(2)

    def scan() -> None:
        ready.wait(timeout=5)
        autopilot.restart_dead_runs(config)

    with patch.object(autopilot, "subprocess") as processes, ThreadPoolExecutor(max_workers=2) as pool:
        processes.Popen.return_value.pid = os.getpid()
        futures = [pool.submit(scan) for _ in range(2)]
        for future in futures:
            future.result(timeout=15)
        processes.Popen.assert_called_once()
    assert autopilot.list_runs(config)[0]["restarts"] == 1


@pytest.mark.parametrize("failure", ["preflight", "launch"])
def test_restart_failure_consumes_attempt(scenario: Scenario, failure: str) -> None:
    s = scenario
    config = s.env.config
    dead_run(s)
    with patch.object(autopilot, "_preflight") as preflight, patch.object(autopilot, "subprocess") as processes:
        if failure == "preflight":
            preflight.side_effect = autopilot.AutopilotError("demo preflight failed")
        else:
            processes.Popen.side_effect = OSError("demo launch failed")
        autopilot.restart_dead_runs(config)
        autopilot.restart_dead_runs(config)
        preflight.assert_called_once()
        assert processes.Popen.call_count == int(failure == "launch")
    event, = s.events.read()
    assert event["step"] == "auto_restart_failed" and f"demo {failure} failed" in event["message"]
    run, = autopilot.list_runs(config, explain_stops=True)
    assert run["dead"] and run["restarts"] == 1
    assert "limit" in run["explanation"]["summary"]


@pytest.mark.parametrize(("case", "reason"), [
    ("removed", "missing_project"), ("unknown", "invalid_state"), ("missing_updated", "invalid_state"),
    ("closed", "closed"),
])
def test_unrestartable_run(scenario: Scenario, case: str, reason: str) -> None:
    s = scenario
    config = s.env.config
    state = dead_run(s)
    if case == "removed":
        change_restart_config(config, "missing_project")
    elif case == "closed":
        integration.create(config, "demo", "M1", by="demo")
        integration.close(config, "demo", state.branch, by="demo")
    else:
        data = asdict(state)
        if case == "unknown":
            data["unknown"] = True
        else:
            del data["updated"]
        (s.directory / "state.json").write_text(json.dumps(data), encoding="utf-8")

    server = SimpleNamespace(schedule_interval=5, pid=os.getpid())
    with patch.object(autopilot, "read_state", return_value=server), patch.object(autopilot, "launch_background") as launch:
        autopilot.restart_dead_runs(config)
        launch.assert_not_called()
        run, = autopilot.list_runs(config, explain_stops=True)
    assert run["restarts"] == 0 and run.get("restart_status") != "pending"
    tracker = NotificationTracker(config.server.data_dir / "notify-state.json", ["autopilot"])
    tracker.update([], [])
    notices = tracker.update([], [], [run])
    if reason == "closed":
        assert not run["dead"] and run["status"] == "closed" and not notices
    else:
        assert run["dead"] and run["restart_status"] == reason
        assert "cannot restart" in run["explanation"]["summary"]
        assert len(notices) == 1 and notices[0].title == "Autopilot M1 dead"
        assert not tracker.update([], [], [run])


def test_dead_run_restart_status(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    dead_run(s)
    assert autopilot.list_runs(config)[0]["restart_status"] == "no_server"
    with patch.object(autopilot, "read_state", return_value=SimpleNamespace(schedule_interval=5, pid=os.getpid())):
        run, = autopilot.list_runs(config, explain_stops=True)
        assert run["restart_status"] == "pending" and "server will restart" in run["explanation"]["summary"]
        with autopilot._ownership(config, "demo"):
            assert autopilot.list_runs(config)[0]["restart_status"] == "restarting"
        (s.directory / "STOP").touch()
        assert autopilot.list_runs(config)[0]["restart_status"] == "stop_requested"


def test_stop_arrives_during_restart_preflight(scenario: Scenario) -> None:
    s = scenario
    dead_run(s)
    with patch.object(autopilot, "_preflight", side_effect=lambda *_: (s.directory / "STOP").touch()), \
            patch.object(autopilot, "subprocess") as processes:
        autopilot.restart_dead_runs(s.env.config)
        processes.Popen.assert_not_called()
    assert (s.directory / "STOP").exists()
    assert s.events.tail(1)[0]["step"] == "auto_restart_failed"


def test_resume_does_not_reset_backoff_attempts(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    config.limits.unavailable_retries = 1
    config.limits.unavailable_backoff_s = [300]
    s.planner.write_spec.side_effect = planner.PlannerError("busy", s.usage, kind="unavailable")
    stop = threading.Event()
    stopped = s.run(sleep=lambda _: stop.set(), stop_event=stop)
    assert stopped.stop_reason == "stop_requested" and stopped.waiting is not None
    assert stopped.waiting["attempt"] == 1
    sleep = Mock()
    result = s.run(sleep=sleep, mode="resume")
    assert result.stop_reason == "planner_error:A" and result.waiting is None
    assert result.counters["planner_calls"] == 2 and result.usage["planner_tokens"] == 24
    assert sleep.call_count == 1 and 0 < sleep.call_args.args[0] <= 300
    assert [e["step"] for e in s.events.read()].count("waiting") == 1


def real_task(s: Scenario, *, reviewed: bool = True) -> tuple[TaskRecord, integration.IntegrationBranch]:
    config = s.env.config
    project = config.project("demo")
    entry = integration.create(config, "demo", "M1", by="autopilot")
    record = s.env.store.create(replace(parse_task(s.env.spec), id="A"), "quick")
    wt = create_worktree(project.repo, project.worktree_root, record.id, entry.branch)
    record.update(state="awaiting_human" if reviewed else "coding",
                  repo=str(wt.repo), worktree=str(wt.path), branch=wt.branch,
                  base_commit=wt.base_commit, base_branch=entry.branch)
    (wt.path / "answer.txt").write_bytes(b"fixed")
    if reviewed:
        record.events.append("audit", round=record.round, violations=[])
        record.events.append("review", verdict="pass")
    s.integration.merge_task.side_effect = integration.merge_task
    return record, entry


@pytest.mark.parametrize("case", ["forbidden", "too_many", "moved", "missing", "retry"])
def test_review_pass_cannot_permit_audit_violation(scenario: Scenario, case: str) -> None:
    s = scenario
    env = s.env
    project = env.config.project("demo")
    project.checks = [CheckSpec("unit", '{python} -c "print(1)"'),
                      CheckSpec("extra", env.command, run="requested"),
                      CheckSpec("other", env.command, run="requested")]
    env.spec.write_text(env.spec.read_text(encoding="utf-8").replace("[Works]", "[{check: extra}]"),
                        encoding="utf-8")
    record, entry = real_task(s, reviewed=False)
    target = Path(entry.worktree)
    wt = Path(record.meta["worktree"])
    record.update(round=1)
    if case in {"forbidden", "retry"}:
        (wt / "protected.txt").write_bytes(b"changed")
        record.events.append("audit", round=1, violations=["Forbidden paths changed: protected.txt"])
        expected = ["audit", "path"]
    elif case == "too_many":
        project.max_changed_files = 1
        (wt / "second.txt").write_bytes(b"second")
        record.events.append("audit", round=1, violations=["Changed 2 files; maximum is 1"])
        expected = ["audit", "path", "path"]
    elif case == "moved":
        git(["commit", "-am", "worker edit"], wt)
        tip = git(["rev-parse", "HEAD"], wt).strip()
        record.events.append("audit", round=1, violations=[f"HEAD moved from {entry.base_commit} to {tip}"])
        expected = ["audit", "history"]
    else:
        record.events.append("audit", round=1, check="sandbox_preflight", ok=True, duration_s=0)
        expected = ["missing_audit"]
    record.transition(State.AWAITING_REVIEW, reason="audit_violation")
    assert s.stopped("parked:A").parked == {"A": "audit_violation"}
    args = env.config, env.store, record.id
    ops.review(*args, verdict="pass", by="agent")
    if case == "retry":
        for _ in range(2):
            assert s.run(mode="resume").parked == {"A": "audit_violation"}
            assert env.store.load(record.id).state == State.AWAITING_HUMAN
            assert git(["rev-parse", "HEAD"], target).strip() == entry.base_commit
            assert not record.events.read({"check", "merge"})
    else:
        s.integration.merge_task.assert_not_called()
    preview = ops.approval_preview(*args)
    assert [key.partition(":")[0] for key in preview.permits] == expected
    approved = ops.approve(*args, by="cli", permits=preview.permits)
    assert wt.is_dir()
    assert record.events.read({"human"})[-1]["permits"] == preview.permits
    assert s.run(mode="resume").status == "completed"
    assert [event["name"] for event in record.events.read({"check"})] == ["unit", "extra"]
    assert [e["to"] for e in record.events.read({"state"})].count("approved") == 1
    assert env.store.load(record.id).meta["commit"] == approved.commit
    assert (target / "answer.txt").read_bytes() == b"fixed"
    if case in {"forbidden", "retry"}:
        assert (target / "protected.txt").read_bytes() == b"changed"


@pytest.mark.parametrize("change", ["content", "additional_path"])
def test_direct_approval_requires_fresh_path_findings(scenario: Scenario, change: str) -> None:
    s = scenario
    record, entry = real_task(s, reviewed=False)
    s.env.config.project("demo").forbidden_paths.append("another.txt")
    wt = Path(record.meta["worktree"])
    (wt / "protected.txt").write_bytes(b"first")
    record.events.append("audit", round=record.round, violations=["Forbidden paths changed: protected.txt"])
    record.transition(State.AWAITING_REVIEW, reason="audit_violation")
    s.stopped("parked:A")
    args = s.env.config, s.env.store, record.id
    ops.review(*args, verdict="pass", by="agent")
    preview = ops.approval_preview(*args)
    (wt / ("protected.txt" if change == "content" else "another.txt")).write_bytes(b"later")
    with pytest.raises(ops.OpsError, match="findings changed"):
        ops.approve(*args, by="cli", permits=preview.permits)
    assert s.env.store.load(record.id).state == State.AWAITING_HUMAN
    assert not record.events.read({"human"})
    assert git(["rev-parse", "HEAD"], wt).strip() == entry.base_commit
    assert s.run(mode="resume").parked == {"A": "audit_violation"}
    assert git(["rev-parse", entry.branch], wt).strip() == entry.base_commit


@pytest.mark.parametrize("case", ["earlier", "everything", "empty_intent", "missing", "after_review"])
def test_merge_findings_require_approval(scenario: Scenario, case: str) -> None:
    s = scenario
    record, entry = real_task(s)
    wt = Path(record.meta["worktree"])
    if case in {"earlier", "everything", "empty_intent"}:
        git(["commit", "-am", "worker edit"], wt)
        if case in {"everything", "empty_intent"}:
            record.update(validation_outputs=["validation.txt"], artifact_paths=["**/*.obj"])
            (wt / "validation.txt").write_bytes(b"validation")
            (wt / "output.obj").write_bytes(b"artifact")
            (wt / ".orch-tmp").mkdir(exist_ok=True)
            (wt / ".orch-tmp/worker.tmp").write_bytes(b"temp")
        else:
            (wt / "more.txt").write_bytes(b"more")
            record.update(round=2)
            record.events.append("audit", round=2, violations=[])
    elif case == "missing":
        record.update(round=2)
        record.events.append("audit", round=2, check="sandbox_preflight", ok=True, duration_s=0)
    else:
        (wt / "protected.txt").write_bytes(b"late change")
    original = git(["rev-parse", "HEAD"], wt).strip()
    if case == "empty_intent":
        record.update(committing=dict(parent=original, tree=git(["rev-parse", "HEAD^{tree}"], wt).strip()))
    args = s.env.config, s.env.store, record.id
    direct = ops.approval_preview(*args)
    assert s.stopped("parked:A").parked == {"A": "audit_violation"}
    assert git(["rev-parse", entry.branch], wt).strip() == entry.base_commit
    preview = ops.approval_preview(*args)
    assert len(preview.findings) == 1 and preview.findings == direct.findings
    approved = ops.approve(*args, by="cli", permits=preview.permits)
    if case in {"everything", "empty_intent"}:
        assert approved.commit == original
        assert not s.env.store.load(record.id).meta.get("committing")
    assert s.run(mode="resume").status == "completed"
    assert s.env.store.load(record.id).state == State.MERGED


@pytest.mark.parametrize("removed", [False, True])
def test_approved_check_failure(scenario: Scenario, removed: bool) -> None:
    s = scenario
    env = s.env
    record, entry = real_task(s)
    project = env.config.project("demo")
    project.checks = [CheckSpec("unit", '''{python} -c "from pathlib import Path; '''
                                '''assert Path('answer.txt').read_bytes() != b'fixed'"''')]
    ops.approve(env.config, env.store, record.id, by="cli")
    path = Path(record.meta["worktree"])
    assert path.is_dir()
    if removed:
        git(["worktree", "remove", str(path)], project.repo)
        env.config.autopilot.max_failures = 1
    plan(env, {"id": "A"}, {"id": "C"})
    other = env.store.create(replace(parse_task(env.spec), id="C"), "quick")
    wt = create_worktree(project.repo, project.worktree_root, other.id, entry.branch)
    other.update(state="awaiting_human", repo=str(wt.repo), worktree=str(wt.path), branch=wt.branch,
                 base_commit=wt.base_commit, base_branch=entry.branch)
    (wt.path / "other.txt").write_bytes(b"other")
    other.events.append("audit", round=other.round, violations=[])
    other.events.append("review", verdict="pass")
    state = s.stopped("parked:A")
    assert state.parked == {"A": "integration_verify_failed"}
    assert state.counters["failures"] == int(not removed)
    assert env.store.load("A").state == (State.APPROVED if removed else State.FAILED)
    assert env.store.load("C").state == State.MERGED
    assert path.is_dir() != removed


@pytest.mark.parametrize("manual", [True, False])
def test_approved_commit_identity(scenario: Scenario, manual: bool) -> None:
    s = scenario
    record, entry = real_task(s)
    ops.approve(s.env.config, s.env.store, record.id, by="cli")
    if manual:
        git(["merge", "--no-ff", "--no-edit", record.meta["branch"]], Path(entry.worktree))
        assert s.run().status == "completed"
        assert s.env.store.load("A").meta["merged_via"] == "detected"
        assert record.events.read({"merge"})[-1]["source"] == "detected"
    else:
        record.events.append("human", action="approve", by="cli", commit=entry.base_commit)
        s.stopped("foreign_state:A")
        s.integration.merge_task.assert_not_called()


def test_restart_after_failed_last_check(scenario: Scenario) -> None:
    s = scenario
    record, entry = real_task(s)
    project = s.env.config.project("demo")
    project.checks = [CheckSpec("unit", '{python} -c "from pathlib import Path; '
                                "assert Path('answer.txt').read_bytes() != b'fixed'\"")]
    with patch.object(integration, "_fail", side_effect=KeyboardInterrupt), patch.object(
            integration._Checkout, "restore"):
        with pytest.raises(KeyboardInterrupt):
            s.run()
    failed, = record.events.read({"check"})
    assert not failed["ok"] and failed["source"] == "integration"
    assert git(["rev-parse", entry.branch], project.repo).strip() == entry.base_commit
    autopilot.schedule(s.env.config, s.env.store, s.launch)
    assert s.env.store.load("A").state == State.AWAITING_HUMAN
    project.checks = [CheckSpec("unit", '{python} -c "print(1)"')]
    state = s.stopped("parked:A")
    assert state.parked == {"A": "integration_verify_failed"} and state.counters["tasks_merged"] == 0
    assert s.env.store.load("A").state == State.FAILED
    assert record.events.read({"check"}) == [failed]
    assert not record.events.read({"merge"}) and Path(failed["log_path"]).exists()
    assert git(["rev-parse", "HEAD"], Path(entry.worktree)).strip() == entry.base_commit


@pytest.mark.parametrize("point", ["branch", "task", "event", "counter"])
def test_restart_merge_accounting(scenario: Scenario, point: str) -> None:
    s = scenario
    record, entry = real_task(s)
    append = EventLog.append
    save = autopilot._Loop.save

    def log(self: EventLog, kind: str, *args: Any, **kwargs: Any) -> dict:
        result = append(self, kind, *args, **kwargs)
        if kind == "autopilot" and kwargs.get("step") == "merged":
            raise KeyboardInterrupt
        return result

    def persist(loop: autopilot._Loop) -> None:
        save(loop)
        if loop.state.counters["tasks_merged"] == 1:
            raise KeyboardInterrupt

    with pytest.MonkeyPatch.context() as mp:
        if point == "branch":
            mp.setattr(integration, "_finish_merge", Mock(side_effect=KeyboardInterrupt))
        elif point == "task":
            mp.setattr(autopilot._Loop, "finish_action", Mock(side_effect=KeyboardInterrupt))
        elif point == "event":
            mp.setattr(EventLog, "append", log)
        else:
            mp.setattr(autopilot._Loop, "save", persist)
        with pytest.raises(KeyboardInterrupt):
            s.run()
    state = s.run(mode="resume")
    assert state.status == "completed" and state.counters["tasks_merged"] == 1
    assert not state.pending_action
    for events in (s.events, record.events):
        merged, = [e for e in events.read({"autopilot"}) if e["step"] == "merged"]
        assert merged["task_id"] == "A"
        assert merged["commit"] == git(["rev-parse", "HEAD"], Path(entry.worktree)).strip()


@pytest.mark.parametrize("change", ["manual", "command"])
def test_final_check_after_baseline(scenario: Scenario, change: str) -> None:
    s = scenario
    config = s.env.config
    record, entry = real_task(s)
    project = config.project("demo")
    target = Path(entry.worktree)
    project.checks = [CheckSpec("unit", '{python} -c "from pathlib import Path; '
                                "assert Path('answer.txt').read_bytes() != b'fixed'\"")]
    if change == "command":
        ops.approve(config, s.env.store, "A", by="cli", merge=True)
        project.checks = [CheckSpec("unit", s.env.command)]

    def baseline(*args: Any, **kwargs: Any) -> integration.BaselineResult:
        result = integration.verify_baseline(*args, **kwargs)
        if change == "command":
            project.checks = [CheckSpec("new", '{python} -c "raise SystemExit(1)"')]
        else:
            ops.approve(config, s.env.store, record.id, by="cli", merge=True)
        return result

    s.integration.verify_baseline = baseline
    s.stopped("final_check_failed:" + ("new" if change == "command" else "unit"))
    event = s.events.tail(2)[0]
    assert event["step"] == "final_check" and not event["ok"] and Path(event["log"]).exists()
    assert git(["rev-parse", "HEAD"], target).strip() == s.env.store.load("A").meta["merge_commit"]
    assert not s.integration.merge_task.called
    assert integration.get(config, project, entry.branch).checked is None


def test_tip_moves_before_completion(scenario: Scenario) -> None:
    s = scenario
    config = s.env.config
    project = config.project("demo")
    project.checks = [CheckSpec("unit", '{python} -c "print(123)"')]
    tree = git(["rev-parse", "HEAD^{tree}"], project.repo).strip()
    verified.write(config.server.data_dir, "demo", tree, project.check_list(), prepare.digest([], project.repo),
                   task="A", round=1, source="task")
    event = autopilot._Loop.event

    def move(loop: autopilot._Loop, step: str, **fields: Any) -> None:
        event(loop, step, **fields)
        if step == "final_check":
            entry, = integration.list_branches(config)
            git(["commit", "--allow-empty", "-m", "other"], Path(entry.worktree))

    with patch.object(autopilot._Loop, "event", move):
        s.stopped("integration_error:M1")
    assert not any(e["step"] == "completed" for e in s.events.read())


@pytest.mark.parametrize("point", ["comments", "notes", "review", "meta", "state"])
def test_resume_interrupted_request(scenario: Scenario, point: str, monkeypatch: pytest.MonkeyPatch) -> None:
    s = scenario
    s.verdicts = ["changes_requested", "pass"]
    s.env.config.limits.max_review_rounds = 1
    write, append, update = Path.write_text, EventLog.append, TaskRecord.update

    class Interrupted(BaseException):
        pass

    def after_text(path: Path, *args: Any, **kwargs: Any) -> int:
        result = write(path, *args, **kwargs)
        if ((point == "comments" and path.name == "r1.md" and path.parent.name == "reviews")
                or (point == "notes" and path.name == "planner_notes.md")):
            raise Interrupted
        return result

    def after_event(log: EventLog, /, event_type: str, *args: Any, **fields: Any) -> dict:
        result = append(log, event_type, *args, **fields)
        if event_type == point and fields.get("verdict", fields.get("to")) == "changes_requested":
            raise Interrupted
        return result

    def after_meta(record: TaskRecord, **fields: Any) -> None:
        update(record, **fields)
        if point == "meta" and fields.get("state") == "changes_requested":
            raise Interrupted

    with monkeypatch.context() as mp, pytest.raises(Interrupted):
        mp.setattr(Path, "write_text", after_text)
        mp.setattr(EventLog, "append", after_event)
        mp.setattr(TaskRecord, "update", after_meta)
        s.run()
    assert s.planner.review_task.call_count == 1
    resumed = s.run(mode="resume", sleep=lambda seconds: None)
    assert resumed.status == "completed"
    record = s.env.store.load("A")
    assert record.meta["review_rounds"] == 1
    assert [event["verdict"] for event in record.events.read({"review"})] == ["changes_requested", "pass"]
    assert s.planner.review_task.call_count == 2
    assert s.launches == ["A", "A"]
