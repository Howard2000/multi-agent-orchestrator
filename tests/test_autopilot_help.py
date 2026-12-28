"""Stop diagnoses must cover the producer and offer valid, read-only suggestions."""

import ast
import json
from pathlib import Path
import shlex
from typing import Any

import pytest

from orch import autopilot, cli, integration
from orch.autopilot_help import Command, Explanation, explain
from orch.events import EventLog
from orch.store import TaskStore


CASES = {
    "completed": "finished M1",
    "stop_requested": "left running",
    "interrupted": "interrupted",
    "launch_error": "could not start",
    "commands_not_approved": "changed checks",
    "final_check_failed:unit": "final check unit failed",
    "baseline_failed:unit": "starting tree failed unit",
    "budget:worker_token_budget": "autopilot.worker_token_budget (101 used, 100 allowed)",
    "blocked:A,B": "A, B",
    "parked:A,B": "parked tasks",
    "max_failures:A,B": "autopilot.max_failures",
    "audit_violation:T-7": "protected.txt",
    "dependency_merge:T-7": "unreviewed dependency inputs",
    "task_over_budget:T-7": "limits.token_budget_per_task",
    "review_rounds:T-7": "limits.max_review_rounds",
    "foreign_state:T-7": "another project or branch",
    "abandoned:T-7": "abandoned",
    "task_failed:T-7:process_left": "123, 789",
    "task_failed:T-7:worker_error": "worker_error",
    "task_failed:T-7:dependency_change": "demo.lock",
    "task_failed:T-7:prepare_failed": "preparation failed",
    "task_failed:T-7:prepare_interrupted": "interrupted dependency installation",
    "task_failed:T-7:sandbox_unavailable": "sandbox was unavailable",
    "task_failed:T-7:reviewer_changed_worktree": "invalidating the checks",
    "integration_conflict:T-7": "conflicted",
    "integration_verify_failed:T-7": "failed unit. The merge was not published",
    "integration_error:T-7": "integration branch",
    "reviewer_quota:T-7": "quota",
    "worker_quota:demo": "Resume after the reset",
    "planner_error:T-7": "review failed",
    "error:T-7": "plan.yaml",
}


def test_worker_quota_explanation(tmp_path: Path) -> None:
    history = EventLog(tmp_path / "autopilot/demo/m1/events.jsonl", "M1")
    history.append("autopilot", step="stopped", reason="worker_quota:demo",
                   message="demo quota is blocked until 2099-04-06T08:00:00+00:00. Resume after the reset.")
    result = explain(run_data("worker_quota:demo"), TaskStore(tmp_path))
    assert "2099-04-06T08:00:00+00:00" in result.summary and "Resume after" in result.summary
    assert result.commands == [Command("orch autopilot resume demo --goal M1", human_only=True)]


def test_every_produced_reason_has_a_case() -> None:
    """Include both direct stops and codes constructed by the exception handlers."""
    tree = ast.parse(Path(autopilot.__file__).read_text(encoding="utf-8-sig"))
    reasons: set[str] = set()

    def collect(expr: ast.expr) -> None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            reasons.add(expr.value.partition(":")[0])
        elif isinstance(expr, ast.BinOp):
            collect(expr.left)
        elif isinstance(expr, ast.IfExp):
            collect(expr.body)
            collect(expr.orelse)
        elif isinstance(expr, ast.JoinedStr):
            first = expr.values[0]
            if isinstance(first, ast.FormattedValue):
                # kind comes from execute, failure comes from merge_task.
                assert ast.unparse(first.value) in {"kind", "failure", "result.failure"}
            else:
                collect(first)
        elif isinstance(expr, ast.Tuple):
            collect(expr.elts[-1])
        else:
            assert ast.unparse(expr) == "str(exc)", "unrecognized stop producer"

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "_Stop":
            collect(node.args[0])
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "self.park":
            if any(kw.arg == "failed" for kw in node.keywords):
                reasons.add("task_failed")
            else:
                collect(node.args[1])
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Attribute) and t.attr == "stop_reason"
                                                for t in ast.walk(node.targets[0])):
            if not isinstance(node.value, ast.Name) and not (isinstance(node.value, ast.Constant)
                                                            and node.value.value is None):
                collect(node.value)
        if isinstance(node, ast.FunctionDef) and node.name == "execute":
            for statement in ast.walk(node):
                if isinstance(statement, ast.Assign) and ast.unparse(statement.targets[0]) in {"kind", "reason"}:
                    collect(statement.value)
    merges = ast.parse(Path(integration.__file__).read_text(encoding="utf-8-sig"))
    for node in ast.walk(merges):
        if isinstance(node, ast.FunctionDef) and node.name == "merge_task":
            for statement in ast.walk(node):
                if isinstance(statement, ast.Assign) and ast.unparse(statement.targets[0]) == "reason":
                    collect(statement.value)
    # Old state files can still contain a task_over_budget stop.
    assert reasons | {"task_over_budget"} == {reason.partition(":")[0] for reason in CASES}


def run_data(reason: str) -> dict[str, Any]:
    return dict(project="demo", milestone="M1", branch="dev/m1", current_task="T-7",
                status="stopped", stop_reason=reason)


def assert_commands(result: Explanation) -> None:
    assert 1 <= len(result.commands) <= 3
    for item in result.commands:
        program, *argv = shlex.split(item.command)
        assert program == "orch"
        args = cli._parse_args(argv)
        assert args.command
        human = (args.command in {"approve", "merge"}
                 or (args.command == "autopilot" and args.autopilot_command in {"start", "resume", "accept"}))
        assert item.human_only == human
        if hasattr(args, "goal"):
            assert args.goal == "M1" and args.project == "demo"
        if hasattr(args, "id"):
            assert args.id == ("demo" if getattr(args, "setup", False) else "T-7")


@pytest.mark.parametrize("reason,expected", CASES.items())
def test_explanation(tmp_path: Path, reason: str, expected: str) -> None:
    store = TaskStore(tmp_path)
    directory = store.tasks_dir / "T-7"
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text(json.dumps(dict(round=1, profile="quick")), encoding="utf-8")
    task = EventLog(directory / "events.jsonl", "T-7")
    task.append("audit", round=1, violations=["protected.txt"])
    task.append("error", round=1, reason="process_left", message="Still running after cleanup: 123, 789")
    task.append("error", reason="dependency_change", changed_inputs=["demo.lock"])
    task.append("error", reason="sandbox_unavailable", message="Sandbox setup failed",
                hint="Repair the demo sandbox.\nAdditional diagnostics")
    task.append("prepare", ok=False, log_path="prepare.log")
    task.append("error", reason="prepare_interrupted", paths=["demo.txt", "HEAD"])
    task.append("error", reason="reviewer_changed_worktree", paths=["demo.txt"])
    task.append("error", reason="integration_verify_failed", step="unit", log="verify.unit.log")
    history = EventLog(tmp_path / "autopilot/demo/m1/events.jsonl", "M1")
    history.append("autopilot", step="budget", name="worker_token_budget", used=101, limit=100)
    history.append("autopilot", step="blocked", dependencies=["A", "B"])
    history.append("autopilot", step="final_check", check="unit", ok=False, log="final.log")
    history.append("autopilot", step="baseline", check="unit", ok=False, log="baseline.log")
    message = ("commands_not_approved: demo: changed checks. Run orch approve --setup demo"
               if reason == "commands_not_approved" else "plan.yaml could not be read")
    history.append("autopilot", step="error", message=message)
    history.append("autopilot", step="stopped", task_left_running=True, reason=reason)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = explain(run_data(reason), store)
    assert expected in result.summary
    assert_commands(result)
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert not (directory / "rounds").exists()
    if reason in {"audit_violation:T-7", "task_over_budget:T-7", "review_rounds:T-7"}:
        assert result.commands == [
            Command("orch diff T-7"),
            Command("orch review T-7 --pass"),
            Command("orch autopilot resume demo --goal M1", human_only=True),
        ]
        assert "Pass only if the changes are acceptable" in result.summary
        assert "orch review T-7 --request-changes <file>" in result.summary
        if reason == "review_rounds:T-7":
            assert "headless reviewer" in result.summary
            assert "raise limits.max_review_rounds and resume to apply the pending review" in result.summary
    if reason == "commands_not_approved":
        assert result.commands == [
            Command("orch approve --setup demo", human_only=True),
            Command("orch autopilot resume demo --goal M1", human_only=True),
        ]
    if reason.startswith("integration_verify_failed"):
        assert result.log == "verify.unit.log"
        assert [c.command for c in result.commands] == ["orch reopen T-7", "orch autopilot resume demo --goal M1"]
    if reason.startswith("final_check_failed"):
        assert result.log == "final.log" and "Repair or undo" in result.summary and "environment" in result.summary
    if reason.startswith("baseline_failed"):
        assert result.log == "baseline.log"
    if reason.endswith("process_left"):
        assert "end" in result.summary and "then reopen" in result.summary
        assert result.commands[0] == Command("orch reopen T-7")
    if reason.endswith("dependency_change"):
        assert result.commands[1].command == "orch approve T-7 --dependencies"
    if reason.endswith("prepare_interrupted"):
        assert "demo.txt, HEAD" in result.summary and "accepts the current files" in result.summary
        assert result.commands[:2] == [Command("orch diff T-7"), Command("orch reopen T-7")]
    if reason.endswith("prepare_failed"):
        assert result.log == "prepare.log"
    if reason.endswith("sandbox_unavailable"):
        assert "--profile quick" in result.commands[0].command
        assert "Sandbox setup failed" in result.summary and "Repair the demo sandbox" in result.summary
        assert "Additional diagnostics" not in result.summary


@pytest.mark.parametrize("parked", [{}, {"T-7": "process_left"}])
def test_budget_resume(tmp_path: Path, parked: dict[str, str]) -> None:
    run = run_data("budget:max_tasks") | dict(parked=parked)
    result = explain(run, TaskStore(tmp_path))
    assert "Raise autopilot.max_tasks" in result.summary and "current limits" in result.summary
    assert result.commands == [Command("orch autopilot show demo --goal M1"),
                               Command("orch autopilot resume demo --goal M1", human_only=True)]


@pytest.mark.parametrize("status", ["closed", "accepted"])
def test_finished_milestone_ignores_parked(tmp_path: Path, status: str) -> None:
    run = run_data("parked:T-7") | dict(status=status, parked={"T-7": "process_left"})
    result = explain(run, TaskStore(tmp_path))
    assert "M1 is finished" in result.summary and not result.parked
    assert not any("resume" in item.command for item in result.commands)


@pytest.mark.parametrize("kind", ["audit_violation", "dependency_merge"])
def test_current_round_findings(tmp_path: Path, kind: str) -> None:
    store = TaskStore(tmp_path)
    directory = store.tasks_dir / "T-7"
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text(json.dumps(dict(round=2)), encoding="utf-8")
    task = EventLog(directory / "events.jsonl", "T-7")
    run = run_data("parked:T-7") | dict(parked={"T-7": kind})
    task.append("audit", round=1, violations=["old-audit.txt"])
    task.append("error", round=1, reason=kind, findings=[dict(text="old-error.txt")])
    assert "old-" not in explain(run, store).parked["T-7"].summary
    task.append("error", round=2, reason=kind, findings=[dict(text="current-error.txt")])
    assert "current-error.txt" in explain(run, store).parked["T-7"].summary
    task.append("audit", round=2, violations=["current-audit.txt"])
    summary = explain(run, store).parked["T-7"].summary
    assert "current-audit.txt" in summary and "current-error.txt" not in summary and "old-" not in summary
    task.append("audit", round=2, violations=[])
    assert ".txt" not in explain(run, store).parked["T-7"].summary


@pytest.mark.parametrize("status,reason", [
    ("running", ""), ("stopped", "parked:A,B,C"), ("stopped", "max_failures:A,B,C"),
])
def test_parked_commands(tmp_path: Path, status: str, reason: str) -> None:
    run = run_data(reason) | dict(status=status, parked={"A": "audit_violation", "B": "dependency_change",
                                                      "C": "integration_verify_failed"})
    result = explain(run, TaskStore(tmp_path))
    assert result.commands == [Command("orch autopilot resume demo --goal M1", human_only=True)]
    assert list(result.parked) == ["A", "B", "C"]
    assert result.parked["A"].commands[-1] == Command("orch review A --pass")
    assert result.parked["B"].commands[-1] == Command("orch approve B --dependencies", human_only=True)
    assert result.parked["C"].commands == [Command("orch reopen C")]
    assert "not published" in result.parked["C"].summary


@pytest.mark.parametrize("state,command", [
    ("awaiting_review", Command("orch review T-7 --pass")),
    ("awaiting_human", Command("orch approve T-7", human_only=True)),
    ("approved", Command("orch merge T-7", human_only=True)),
])
def test_parked_finding_action(tmp_path: Path, state: str, command: Command) -> None:
    store = TaskStore(tmp_path)
    directory = store.tasks_dir / "T-7"
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text(json.dumps(dict(round=1, state=state)), encoding="utf-8")
    task = EventLog(directory / "events.jsonl", "T-7")
    task.append("error", round=1, reason="audit_violation", findings=[dict(key="path", text="protected.txt")])
    run = run_data("parked:T-7") | dict(parked={"T-7": "audit_violation"})
    result = explain(run, store).parked["T-7"]
    assert result.commands[-1] == command and "protected.txt" in result.summary
    if state == "awaiting_review":
        assert "--request-changes" in result.summary and "person to approve" in result.summary


def test_missing_files_unknown_and_dead(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    for reason in CASES:
        result = explain(run_data(reason), store)
        assert result.summary and "unrecognized" not in result.summary
        assert_commands(result)
    result = explain(run_data("future_stop:T-7"), store)
    assert "unrecognized" in result.summary
    assert result.log == str(tmp_path / "autopilot/demo/m1/events.jsonl")
    assert_commands(result)
    dead = explain(run_data("interrupted") | dict(status="running", dead=True), store)
    assert "exited unexpectedly" in dead.summary
    assert_commands(dead)
    assert not list(tmp_path.iterdir())


def test_dead_run_uses_background_log_only_with_content(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    run = run_data("interrupted") | dict(status="running", dead=True)
    directory = tmp_path / "autopilot/demo/m1"
    directory.mkdir(parents=True)
    events = directory / "events.jsonl"
    EventLog(events, "M1").append("autopilot", step="started")
    output = directory / "autopilot.log"
    output.touch()
    assert explain(run, store).log == str(events)
    output.write_text("Unexpected exit\n", encoding="utf-8")
    assert explain(run, store).log == str(output)


def test_driver_exception_is_shortened(tmp_path: Path) -> None:
    reason = "task_failed:T-7:Driver error: " + "x" * 500 + "\nTraceback details"
    result = explain(run_data(reason), TaskStore(tmp_path))
    assert "Driver error" in result.summary
    assert "Traceback" not in result.summary and "\n" not in result.summary
    assert len(result.summary) < 500


def test_review_failure_and_failed_rollback(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    path = store.tasks_dir / "T-7"
    path.mkdir(parents=True)
    (path / "meta.json").write_text("{}", encoding="utf-8")
    task = EventLog(path / "events.jsonl", "T-7")
    task.append("state", to="failed", reason="reviewer_changed_worktree")
    result = explain(run_data("planner_error:T-7"), store)
    assert "reviewer modified" in result.summary and result.commands[1].command == "orch reopen T-7"
    task.append("error", reason="integration_verify_failed", step="lint", message="could not roll back demo")
    result = explain(run_data("integration_verify_failed:T-7"), store)
    assert "Rollback failed" in result.summary and "undone" not in result.summary
    task.append("state", to="failed", reason="integration_conflict", rollback_failed=True)
    result = explain(run_data("integration_conflict:T-7"), store)
    assert "Rollback failed" in result.summary
    assert "inspect and clean the integration checkout before reopening" in result.summary.lower()
    assert "task worktree" not in result.summary


@pytest.mark.parametrize(("status", "phrase", "resume"), [
    ("pending", "server will restart", False), ("restarting", "server is restarting", False),
    ("no_server", "No server is running", True), ("limit", "restart limit", True),
    ("stop_requested", "stop was requested", True), ("disabled", "disabled", True),
])
def test_restart_explanation(tmp_path: Path, status: str, phrase: str, resume: bool) -> None:
    run = run_data("") | dict(status="running", dead=True, restart_status=status)
    result = explain(run, TaskStore(tmp_path))
    assert phrase in result.summary
    assert any(" resume " in item.command for item in result.commands) == resume


@pytest.mark.parametrize(("status", "reason", "action"), [
    ("missing_project", "Project 'demo' is missing", "Restore its configuration"),
    ("invalid_state", "incompatible fields", "Restore a compatible state.json"),
    ("invalid_branch", "branch could not be resolved", "Check the repository"),
    ("invalid_registry", "registry could not be read", "Repair the project registry"),
])
def test_unrestartable_run_explanation(tmp_path: Path, status: str, reason: str, action: str) -> None:
    run = run_data("") | dict(status="running", dead=True, restart_status=status)
    result = explain(run, TaskStore(tmp_path))
    assert "cannot restart" in result.summary and reason in result.summary and action in result.summary
    assert_commands(result)
    assert not any(" resume " in item.command for item in result.commands)


def test_retry_limit_explanations(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    run = run_data("planner_error:T-7")
    run["events"] = [dict(step="error", kind="unavailable", retries=2)]
    assert "after 2 retries" in explain(run, store).summary
    run["events"] = [dict(step="error", kind="quota", reset_at="2099-01-01T00:00:00Z", quota_wait_s=3600)]
    summary = explain(run, store).summary
    assert "3600" in summary and "2099-01-01" in summary


def test_outdated_run_needs_resume_only(tmp_path: Path) -> None:
    history = EventLog(tmp_path / "autopilot/demo/m1/events.jsonl", "M1")
    history.append("autopilot", step="error", reason="commands_not_approved", stale_config=True,
                   message="The file on disk is already approved. Resume the Autopilot run.")
    result = explain(run_data("commands_not_approved"), TaskStore(tmp_path))
    assert "already approved" in result.summary
    assert result.commands == [Command("orch autopilot resume demo --goal M1", human_only=True)]
