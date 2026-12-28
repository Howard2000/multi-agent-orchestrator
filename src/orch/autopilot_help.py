"""Read-only diagnosis of run stops and parked tasks from their histories."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
import shlex
from typing import TYPE_CHECKING, Any

from orch.events import EventLog
from orch.integration import milestone_slug
from orch.store import StoreError, TaskStore

if TYPE_CHECKING:
    from orch.autopilot import RunState


@dataclass(frozen=True)
class Command:
    command: str
    human_only: bool = False


@dataclass(frozen=True)
class TaskExplanation:
    summary: str
    log: str | None
    commands: list[Command]


@dataclass(frozen=True)
class Explanation(TaskExplanation):
    parked: dict[str, TaskExplanation] = field(default_factory=dict)


def _latest(events: list[dict], **fields: object) -> dict:
    return next((e for e in reversed(events) if all(e.get(k) == v for k, v in fields.items())), {})


def _read(log: EventLog) -> list[dict]:
    try:
        return log.read()
    except OSError:
        return []


def _detail(message: str) -> str:
    return " ".join(message.splitlines()[0].split())[:400].rstrip(".") if message else ""


def _check_log(path: str | None, fallback: str) -> str:
    # Runner keeps stderr separately. A failed launch can leave both logs empty.
    if not path:
        return fallback
    try:
        if Path(path).stat().st_size:
            return path
        if Path(path + ".stderr").stat().st_size:
            return path + ".stderr"
        return fallback
    except OSError:
        return path


def explain(run: dict[str, Any] | RunState, store: TaskStore) -> Explanation:
    """Suggest commands only. A manual resume uses the current configuration's budget limits."""
    data = run if isinstance(run, dict) else asdict(run)
    project, goal = data["project"], data["milestone"]
    directory = store.tasks_dir.parent / "autopilot" / project / milestone_slug(goal)
    history = EventLog(directory / "events.jsonl", goal)
    if data.get("status") in {"closed", "accepted"}:
        return Explanation(f"Milestone {goal} is finished.", str(history.path), [])
    events = data.get("events")
    if events is None:
        events = _read(history)
    result = _diagnose(data, store, history, events)
    for task_id, reason in data.get("parked", {}).items():
        kind = "task_failed"
        if (reason in {"audit_violation", "dependency_merge", "review_rounds", "abandoned"}
                and task_id not in data.get("failed_ids", {})):
            kind = reason
        result.parked[task_id] = _explain_task(store, project, events, str(history.path), task_id, kind, reason)
    return result


def _diagnose(data: dict[str, Any], store: TaskStore, history: EventLog, events: list[dict]) -> Explanation:
    project, goal = data["project"], data["milestone"]
    directory = history.path.parent
    stopped = _latest(events, step="stopped")
    reason = data.get("stop_reason") or stopped.get("reason") or "unknown"
    kind, _, argument = reason.partition(":")
    subject, _, failure = argument.partition(":")
    task = data.get("current_task") or stopped.get("task_id")
    log = str(history.path)
    target = f"{shlex.quote(project)} --goal {shlex.quote(goal)}"
    resume = Command(f"orch autopilot resume {target}", human_only=True)
    show = Command(f"orch autopilot show {target}")
    progress = Command(f"orch progress {shlex.quote(project)}")
    error = _latest(events, step="error")
    detail = _detail(error.get("message", ""))

    if data.get("dead") or data.get("status") == "dead":
        output = directory / "autopilot.log"
        with suppress(OSError):
            if output.is_file() and output.stat().st_size:
                log = str(output)
        last = f" while handling {task}" if task else ""
        inspect = Command(f"orch status {task}") if task else progress
        status = data.get("restart_status", "no_server")
        blocked = {
            "invalid_config": "The server configuration is unreadable or invalid. Restore a valid configuration.",
            "data_dir_changed": "The configured server.data_dir no longer matches the running server.",
            "missing_project": f"Project {project!r} is missing from the configuration. Restore its configuration.",
            "invalid_state": "The saved run state has missing, unknown or incompatible fields. "
                             "Restore a compatible state.json or use the orch version that wrote it.",
            "invalid_registry": "The integration registry could not be read. Repair the project registry.",
            "invalid_branch": "The integration branch could not be resolved. Check the repository and branch prefix.",
        }
        if status in blocked:
            return Explanation(f"The Autopilot process exited unexpectedly{last}. "
                               f"The server cannot restart this run. {blocked[status]}",
                               log, [inspect if task else Command("orch autopilot status")])
        recovery = {
            "pending": "The server will restart this run on a scheduler tick.",
            "restarting": "The server is restarting this run.",
            "disabled": "Automatic restart is disabled (autopilot.auto_restart is 0).",
            "limit": "The automatic restart limit has been reached.",
            "stop_requested": "A stop was requested, so the server will leave this run stopped.",
            "no_server": "No server is running with scheduling enabled.",
        }[status]
        commands = [inspect] if status in {"pending", "restarting"} else [inspect, resume]
        if events and events[-1].get("step") == "auto_restart_failed":
            recovery += f" Last restart failed ({_detail(events[-1].get('message', ''))})."
            log = str(history.path)
        return Explanation(f"The Autopilot process exited unexpectedly{last}. {recovery}", log, commands)
    if data.get("status") in {"running", "stopping"} and data.get("parked"):
        return Explanation("Parked tasks need attention. Resume after the run stops to reconsider them.", log, [resume])
    if kind == "parked":
        return Explanation(f"Only parked tasks ({argument}) and their dependents remain. "
                           "Resolve the parked tasks before resuming.", log, [resume])
    if kind == "commands_not_approved":
        if error.get("stale_config"):
            return Explanation(detail, log, [resume])
        return Explanation(detail or "Project settings need approval.", log,
                           [Command(f"orch approve --setup {shlex.quote(project)}", human_only=True), resume])
    if kind == "max_failures":
        return Explanation(f"Autopilot reached autopilot.max_failures ({argument}). "
                           "Check for a common cause before resuming.", log, [resume])
    if kind == "completed":
        return Explanation(f"Autopilot finished {goal}. Review the integration branch before acceptance.", log, [show])
    if kind in {"stop_requested", "interrupted"}:
        summary = "Autopilot stopped on request." if kind == "stop_requested" else "Autopilot was interrupted."
        if task and stopped.get("task_left_running"):
            return Explanation(f"{summary} Task {task} was left running or waiting.", log,
                               [Command(f"orch status {task}"), resume])
        return Explanation(summary, log, [resume])
    if kind == "budget":
        budget = _latest(events, step="budget", name=argument)
        key = {"worker_token_budget": "worker_tokens", "planner_token_budget": "planner_tokens",
               "planner_cost_budget_usd": "planner_cost_usd", "max_tasks": "tasks_submitted"}.get(argument)
        counts = data.get("counters" if argument == "max_tasks" else "usage", {})
        used = budget.get("used", counts.get(key, "?"))
        limit = budget.get("limit", data.get("budgets", {}).get(argument, "?"))
        return Explanation(f"Autopilot reached autopilot.{argument} ({used} used, {limit} allowed). "
                           f"Raise autopilot.{argument} in the configuration and resume the run. "
                           "A manual resume uses the current limits.", log, [show, resume])
    branch = data.get("branch", "the integration branch")
    if kind == "blocked":
        blocked = _latest(events, step="blocked")
        missing = ", ".join(blocked.get("dependencies", [])) or argument
        return Explanation(f"Unmerged dependencies block {goal} ({missing}). "
                           f"Check the plan and ensure those changes are in {branch} before resuming.",
                           log, [progress, resume])
    if kind in {"baseline_failed", "final_check_failed"}:
        baseline = kind == "baseline_failed"
        result = _latest(events, step="baseline" if baseline else "final_check")
        check = result.get("check") or argument
        message = _detail(result.get("message", ""))
        diagnostic = f" ({message})" if message else ""
        failure = (f"The starting tree failed {check} before task selection" if baseline
                   else f"The final check {check} failed on {branch}")
        return Explanation(f"{failure}{diagnostic}. Repair or undo the changes on the integration branch "
                           "or fix the check environment, then resume the run.",
                           _check_log(result.get("log"), log), [resume])
    if kind in {"launch_error", "integration_error", "error"}:
        summary = {
            "launch_error": "The background Autopilot process could not start",
            "integration_error": f"Autopilot could not use the integration branch for {subject}",
            "error": f"Autopilot encountered an error while processing {subject}",
        }[kind]
        if detail:
            summary += f" ({detail})"
        return Explanation(f"{summary}. Correct the reported problem before resuming.", log,
                           [show if kind == "integration_error" else progress, resume])
    if kind == "worker_quota":
        message = stopped.get("message") or f"{argument} quota wait exceeds the task limit. Resume after the reset."
        return Explanation(message, log, [resume])
    if kind in {"reviewer_quota", "planner_error"} and error.get("kind") == "quota":
        reset = f" Quota resets at {error['reset_at']}." if error.get("reset_at") else ""
        return Explanation(f"The next quota wait for {subject} exceeds the run limit "
                           f"({error.get('quota_wait_s', 0):g} seconds already reserved).{reset} "
                           "Wait for quota before resuming.", log, [resume])
    if kind == "planner_error" and error.get("kind") == "unavailable":
        return Explanation(f"Planning or review for {subject} remained unavailable after "
                           f"{error.get('retries', 0)} retries. Check service availability before resuming.",
                           log, [resume])
    if kind == "reviewer_quota":
        when = f" ({detail})" if detail else ""
        return Explanation(f"The reviewer ran out of quota on {subject}{when}. "
                           "Wait for the quota to reset before resuming the review.", log, [resume])

    if kind in {"task_failed", "planner_error", "integration_conflict", "integration_verify_failed",
                "audit_violation", "dependency_merge", "task_over_budget", "review_rounds", "abandoned", "foreign_state"}:
        diagnosis = _explain_task(store, project, events, log, subject, kind, failure, detail)
        return Explanation(diagnosis.summary, diagnosis.log, [*diagnosis.commands, resume])
    return Explanation(f"Autopilot stopped for an unrecognized reason ({reason}). Inspect the run event log.",
                       log, [progress, resume])


def _explain_task(store: TaskStore, project: str, events: list[dict], log: str, subject: str,
                  kind: str, failure: str, detail: str = "") -> TaskExplanation:
    task_events: list[dict] = []
    task_log = log
    meta: dict[str, Any] = {}
    if subject:
        try:
            record = store.load(subject)
            meta = record.meta
            task_events = _read(record.events)
            if task_events:
                task_log = str(record.events.path)
        except (StoreError, OSError):
            pass
    progress = Command(f"orch progress {shlex.quote(project)}")
    report = Command(f"orch report {subject}")
    diff = Command(f"orch diff {subject}")
    reopen = Command(f"orch reopen {subject}")
    if kind == "planner_error":
        state = _latest(task_events, type="state")
        if state.get("reason") == "reviewer_changed_worktree" or "reviewer_changed_worktree" in detail:
            kind, failure = "task_failed", "reviewer_changed_worktree"
        else:
            message = f" ({detail})" if detail else ""
            return TaskExplanation(f"Planning or review failed for {subject}{message}. Check the planner output and settings.",
                                   log, [])
    if kind == "foreign_state":
        return TaskExplanation(f"Task {subject} belongs to another project or branch, or its commit does not "
                               "match the milestone or human approval. "
                               "Reconcile the task with the milestone plan before resuming.", log, [report, progress])
    if kind == "abandoned":
        return TaskExplanation(f"Task {subject} was abandoned. Replace it in the plan or remove it and fix its dependencies.",
                               task_log, [report, progress])
    if kind in {"audit_violation", "dependency_merge"}:
        findings = []
        for event in reversed(task_events):
            if event.get("round") != meta.get("round"):
                continue
            if event["type"] == "audit" and "violations" in event:
                findings = event["violations"]
                break
            if event["type"] == "error" and event.get("reason") == kind and "findings" in event:
                findings = [item["text"] for item in event["findings"]]
                break
        what = f" ({', '.join(findings)})" if findings else ""
        issue = "has unreviewed dependency inputs" if kind == "dependency_merge" else "failed its worktree audit"
        summary = f"Task {subject} {issue}{what}."
        if meta.get("state") == "approved":
            return TaskExplanation(f"{summary} A person must review the new findings and merge the approved "
                                   "commit before resuming.", task_log,
                                   [diff, Command(f"orch merge {subject}", human_only=True)])
        if meta.get("state") == "awaiting_human":
            return TaskExplanation(f"{summary} A person must review and approve the findings, then resume the run.",
                                   task_log, [diff, Command(f"orch approve {subject}", human_only=True)])
        return TaskExplanation(f"{summary} Use orch review {subject} --request-changes <file> to request revisions. "
                               "Pass only if the changes are acceptable, then ask a person to approve. "
                               "A passing review permits no violations.", task_log,
                               [diff, Command(f"orch review {subject} --pass")])
    if kind in {"task_over_budget", "review_rounds"}:
        alternative = f"use orch review {subject} --request-changes <file> to request revisions before resuming"
        if kind == "task_over_budget":
            summary = f"Task {subject} exceeded limits.token_budget_per_task."
        else:
            summary = f"The headless reviewer reached limits.max_review_rounds for {subject}."
            alternative += ", or raise limits.max_review_rounds and resume to apply the pending review"
        return TaskExplanation(f"{summary} Pass only if the changes are acceptable, or {alternative}.",
                               task_log, [diff, Command(f"orch review {subject} --pass")])
    if kind == "task_failed" and failure in {"integration_verify_failed", "integration_conflict"}:
        kind = failure
    if kind in {"integration_verify_failed", "integration_conflict"}:
        problem = _latest(task_events, type="error", reason=kind) or _latest(events, step="merge_failed", task_id=subject)
        if meta.get("state") == "approved":
            return TaskExplanation(f"Task {subject} is still approved after {kind}. Its worktree is gone. "
                                   "Inspect the failure and correct the cause before resuming.",
                                   _check_log(problem.get("log"), task_log), [report])
        rollback_failed = _latest(task_events, type="state").get(
            "rollback_failed", "could not roll back" in problem.get("message", ""),
        )
        if kind == "integration_conflict":
            advice = ("Rollback failed. Inspect and clean the integration checkout before reopening."
                      if rollback_failed else "Resolve the conflict in the task worktree before reopening.")
            return TaskExplanation(f"Task {subject} conflicted with the integration branch. {advice}",
                                   task_log, [diff, reopen])
        failed = _latest(task_events, type="check", source="integration", ok=False)
        step = problem.get("step") if problem.get("type") == "error" else problem.get("check")
        check = step or failed.get("name") or "verification"
        rollback = ("Rollback failed, so inspect the integration branch before reopening."
                    if rollback_failed else "The merge was not published.")
        return TaskExplanation(f"The merge of {subject} failed {check}. {rollback}",
                               _check_log(problem.get("log") or failed.get("log_path"), task_log), [reopen])
    failure = failure or _latest(events, step="task_failed", task_id=subject).get("reason", "unknown")
    problem = _latest(task_events, type="error", reason=failure)
    cause = problem.get("log") or problem.get("log_path") or task_log
    if failure == "commands_not_approved":
        if problem.get("stale_config"):
            return TaskExplanation(problem["message"], cause, [reopen])
        return TaskExplanation(problem.get("message") or "Project settings need approval.", cause,
                               [Command(f"orch approve --setup {shlex.quote(project)}", human_only=True), reopen])
    if failure == "dependency_change":
        paths = ", ".join(problem.get("changed_inputs", [])) or "dependency inputs"
        return TaskExplanation(f"Task {subject} changed {paths}. Approve the dependency changes only after review.",
                               cause, [diff, Command(f"orch approve {subject} --dependencies", human_only=True)])
    if failure == "reviewer_changed_worktree":
        paths = ", ".join(problem.get("paths", []))
        changed = f" ({paths})" if paths else ""
        return TaskExplanation(f"The reviewer modified the worktree for {subject}{changed}, invalidating the checks. "
                               "Inspect and correct the changes before reopening.", cause, [diff, reopen])
    if failure == "process_left":
        message = problem.get("message") or ", ".join(
            str(child["pid"]) for child in meta.get("children", []) if child.get("role") == "prepare"
        )
        detail = f" ({message})" if message else ""
        return TaskExplanation(f"Installer cleanup failed for {subject}{detail}. "
                               "Check the PIDs, end any remaining installer processes, then reopen the task.",
                               cause, [reopen])
    if failure == "prepare_interrupted":
        paths = ", ".join(problem.get("paths", [])) or "the checkout"
        return TaskExplanation(f"An interrupted dependency installation changed {paths} for {subject}. "
                               "Inspect the worktree and undo unwanted changes. Reopening accepts the current files.",
                               cause, [diff, reopen])
    if failure == "prepare_failed":
        step = _latest(task_events, type="prepare", ok=False)
        message = _detail(problem.get("message", ""))
        hint = f" ({message})" if message else ""
        return TaskExplanation(f"Dependency preparation failed for {subject}{hint}. Fix preparation before reopening.",
                               _check_log(step.get("log_path"), cause), [reopen])
    if failure == "sandbox_unavailable":
        path = store.tasks_dir / subject / "rounds" / f"r{meta.get('round')}.sandbox-preflight.txt"
        profile = meta.get("profile")
        option = f" --profile {shlex.quote(profile)}" if profile else ""
        doctor = Command(f"orch doctor {shlex.quote(project)} --no-build{option}")
        message = _detail(problem.get("message", ""))
        diagnostic = f" ({message})" if message else ""
        hint = _detail(problem.get("hint", "")) or "Repair it and check it with doctor"
        return TaskExplanation(f"The worker sandbox was unavailable for {subject}{diagnostic}. {hint}.",
                               str(path) if path.is_file() else cause, [doctor, reopen])
    check_event = _latest(task_events, type="check")
    if check_event.get("ok") or check_event.get("round") != meta.get("round"):
        check_event = {}
    check = f" during {check_event['name']}" if check_event.get("name") else ""
    message = _detail(problem.get("message", ""))
    failure = _detail(failure)
    diagnostic = f"{failure}: {message}" if message else failure
    return TaskExplanation(f"Task {subject} failed{check} ({diagnostic}). "
                           "Inspect the report and fix the cause before reopening.",
                           _check_log(check_event.get("log_path"), cause), [report, reopen])
