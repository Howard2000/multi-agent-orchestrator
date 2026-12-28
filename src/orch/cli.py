"""Foreground task execution and inspection commands."""

import argparse
from codecs import BOM_UTF8
from collections import deque
from collections.abc import Sequence
from dataclasses import asdict
from datetime import date, datetime, timedelta
import http.client
import json
import math
import os
from pathlib import Path
import signal
import sys
import subprocess
import time
import threading
from typing import Any, BinaryIO
from urllib.parse import urlsplit

import psutil
import yaml

from orch import __version__, approval_request, autopilot, confirm, home, integration, onboarding, open_issues, ops
from orch import agent_setup, guide, packs, planner, programs, rejections, stats, upgrade, winfocus
from orch.agy_setup import setup_agy
from orch.claude_setup import SetupError, orch_command_prefix, setup_claude
from orch.config import MERGE_METHODS, Config, ConfigError, Project, load_config
from orch.events import EventLog
from orch.launch import background_options, console_python, launch_driver as _launch_driver, spawn_breakaway
from orch.locks import LockError
from orch.doctor import DoctorError, DoctorReport, run_doctor
from orch.pipeline import RunOptions, drive_task, run_task
from orch.plan.handoff import render_briefing, write_task_note
from orch.plan.gantt import gantt_rows, to_csv, to_json, to_mermaid
from orch.plan.importer import import_csv
from orch.plan.model import PlanError, load_plan
from orch.plan.progress import collect_progress
from orch.proc import process_created
from orch.quota import RemainingQuota, clear_worker, worker_blocks
from orch.scheduler import RUNNING_STATES, WAITING_STATES, SchedulerError, driver_alive, matches_config, schedule
from orch.server_state import ServerError, ServerState, live_process, read_state
from orch.states import State, TERMINAL
from orch.store import StoreError, TaskRecord, TaskStore
from orch.taskspec import TaskSpec, TaskSpecError
from orch.workers import configured_worker, get_worker
from orch.worktree import (
    SandboxDelete, Worktree, WorktreeError, diff,
    export_commit_patch, git, open_worktree, remove_worktree,
)


class _ConsoleEvents(EventLog):
    def append(self, type: str, round: int | None = None, **fields: Any) -> dict:
        event = super().append(type, round=round, **fields)
        if type == "state":
            print(f"{self.task_id}: {event['from']} -> {event['to']}", flush=True)
        return event


class _ConsoleStore(TaskStore):
    def _draft(self, spec: TaskSpec, profile: str, directory: Path) -> TaskRecord:
        record = super()._draft(spec, profile, directory)
        print(f"{record.id}: draft", flush=True)
        record.events = _ConsoleEvents(record.events.path, record.id)
        return record


def _default_config_path() -> Path:
    return home.default_config_path(Path(__file__))


def _infer_project(config: Config, *, allow_outside: bool = False) -> str | None:
    matches = home.matching_projects(config)
    if len(matches) == 1:
        return matches[0]
    if not matches and allow_outside:
        return None
    reason = "Multiple projects match" if matches else "No project matches"
    raise ConfigError(f"{reason} {Path.cwd()}. Specify a project. Configured projects: "
                      + (", ".join(config.projects) or "(none)"))


def _overview(config: Config) -> int:
    matches = home.matching_projects(config)
    if len(matches) != 1:
        if matches:
            print("Multiple projects match this repository. Specify a project name.")
        print("Configured projects:")
        for project in config.projects.values():
            print(f"  {project.name}  {project.repo}")
        if not config.projects:
            print("  (none)  Run orch project add demo --repo . in a Git repository.")
        return 0

    name = matches[0]
    print(f"Project: {name}")
    running = [run["milestone"] for run in autopilot.list_runs(config, name)
               if run["status"] == "running" and not run.get("dead")]
    print("Running milestone: " + (", ".join(running) or "(none)"))
    attention = {State.AWAITING_REVIEW, State.AWAITING_HUMAN, State.FAILED, State.APPROVED}
    tasks = [record for record in TaskStore(config.server.data_dir).list()
             if record.meta["project"] == name and record.state in attention and matches_config(config, record)]
    print("Needs attention: " + (", ".join(f"{r.id} ({r.state.value})" for r in tasks) or "(none)"))
    commands = []
    if tasks:
        commands.append(f"orch report {tasks[0].id}")
    if running:
        commands.append("orch autopilot status")
    commands.extend(["orch progress", "orch handoff"])
    print("Next:", *commands[:3], sep="\n  ")
    return 0


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


STOP_STATES = TERMINAL | {State.AWAITING_REVIEW, State.AWAITING_HUMAN}


def _task_worktree(config: Config, record: TaskRecord) -> Worktree:
    if not record.meta.get("worktree") or not record.meta.get("base_commit"):
        raise WorktreeError(f"{record.id}: no worktree/base_commit recorded")
    project = config.project(record.meta["project"])
    return open_worktree(project.repo, Path(record.meta["worktree"]),
                         record.meta["branch"], record.meta["base_commit"])


def _task_diff(config: Config, record: TaskRecord, *, stat: bool = False) -> str:
    """The reviewable diff shared by the CLI and read-only web API."""
    wt = _task_worktree(config, record)
    project = config.project(record.meta["project"])
    return diff(wt, stat=stat, exclude=set(record.meta.get("validation_outputs", [])),
                artifact_paths=record.meta.get("artifact_paths", project.artifact_paths))


def _submission_fields(result: ops.Submitted) -> dict:
    fields = {"id": result.id, "state": result.state, "pid": result.pid}
    if result.waiting:
        fields.update(waiting=True, busy=result.busy, limit=result.limit)
    else:
        fields["log"] = result.log
    return fields


def _submitted(result: ops.Submitted, as_json: bool) -> None:
    if as_json:
        print(_json(_submission_fields(result)))
    else:
        detail = (f"waiting for a worker slot, {result.busy}/{result.limit} busy"
                  if result.waiting else f"pid {result.pid}")
        print(f"{result.id}: {result.state} ({detail})")


def _wait(config: Config, store: TaskStore, task_id: str, until: str, timeout: float | None,
          interval: float, as_json: bool) -> int:
    try:
        targets = {State(value.strip()) for value in until.split(",")}
    except ValueError as exc:
        raise StoreError(f"--until: {exc}") from exc
    if interval <= 0 or (timeout is not None and timeout < 0):
        raise StoreError("--interval must be positive and --timeout nonnegative")

    def load() -> TaskRecord:
        for _ in range(2):
            try:
                return store.load(task_id)
            except StoreError as exc:
                if not isinstance(exc.__cause__, (OSError, UnicodeError, ValueError)):
                    raise
                time.sleep(0.05)
        return store.load(task_id)

    started = time.monotonic()
    while True:
        record = load()
        if (record.state not in targets and record.state in WAITING_STATES | RUNNING_STATES
                and not driver_alive(record)):
            try:
                schedule(config, store, launch=lambda candidate: _launch_driver(config, candidate))
            except SchedulerError as exc:
                print(f"Scheduling failed: {exc}", file=sys.stderr)
            record = load()
        if record.state in targets:
            code = 0
        elif record.state in STOP_STATES:
            code = 3
        elif record.state not in WAITING_STATES | RUNNING_STATES and not driver_alive(record):
            code = 4
        elif timeout is not None and time.monotonic() - started >= timeout:
            code = 5
        else:
            delay = interval if timeout is None else min(interval, max(0, timeout - (time.monotonic() - started)))
            time.sleep(delay)
            continue
        states = record.events.read({"state"})
        reason = states[-1].get("reason") if states else None
        result = {"id": record.id, "state": record.state.value, "round": record.round,
                  "profile": record.meta["profile"],
                  "tokens_billable": record.meta.get("tokens_billable", 0),
                  "reason": reason, "exit": code}
        print(_json(result) if as_json else
              f"{record.id}: {record.state.value} (round {record.round}, "
              f"profile {result['profile']}, billable {result['tokens_billable']})"
              + (f": {str(reason).replace(chr(10), ' ')}" if reason else ""))
        return code


def _review(config: Config, store: TaskStore, task_id: str, args: argparse.Namespace) -> int:
    def read_review_text(path: Path | None, label: str) -> str | None:
        if path is None:
            return None
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise StoreError(f"{path}: {exc}") from exc
        if not text.strip():
            raise StoreError(f"{path}: {label} must be non-empty")
        return text

    def read_list(path: Path | None, label: str) -> list:
        text = read_review_text(path, label)
        if text is None:
            return []
        try:
            try:
                value = json.loads(text)
            except json.JSONDecodeError:
                value = yaml.safe_load(text)
            if label == "open_issues":
                return open_issues.normalize(value)
            return open_issues.answers(value, "pass", received_issues=open_issues.received(store, ops._load(store, task_id)))
        except (ValueError, yaml.YAMLError, RecursionError) as exc:
            raise StoreError(f"{path}: {exc}") from exc

    issues = read_list(args.open_issues, "open_issues")
    if issues and not args.pass_review:
        raise StoreError(f"{args.open_issues}: --open-issues requires --pass")
    if args.carried and not args.pass_review:
        raise StoreError(f"{args.carried}: --carried requires --pass")
    carried = read_list(args.carried, "carried")
    categories = [name for value in args.category for name in value.split(",")] if args.category else None
    result = ops.review(
        config, store, task_id, verdict="pass" if args.pass_review else "changes_requested",
        notes=read_review_text(args.notes, "planner notes"),
        comments=read_review_text(args.request_changes, "review comments"), by=args.by,
        categories=categories, lesson=args.lesson, open_issues=issues, carried=carried or None,
        launch=lambda candidate: _launch_driver(config, candidate),
    )
    if isinstance(result, ops.Submitted):
        _submitted(result, args.json)
    else:
        print(_json({"id": result.id, "state": result.state.value}) if args.json else
              f"{result.id}: {result.state.value}. The reviewer has no objection. A pass permits no violations.")
    return 0


def _print_acceptance(view: dict[str, Any]) -> None:
    print(f"{view['project']}/{view['milestone']}  {view['branch']} → {view['base_branch']}  ({view['state']})")
    run = view["run"]
    if run:
        print(f"Run: {run['status']}  {run.get('stop_reason') or ''}" + (" (dead)" if run["dead"] else ""))
        for task_id, reason in run.get("parked", {}).items():
            print(f"Parked: {task_id} ({reason})")
        print(f"Usage: {run.get('usage', {})}  Budgets: {run.get('budgets', {})}")
    else:
        print("Run: none")
    print("Task\tTitle\tVerified\tReviews\tVerdict\tTokens\tMerge commit\tMethod\tBy")
    for task in view["tasks"]:
        verified = str(task["verified"])
        if origin := task.get("reused_from"):
            verified += f" (reused from {origin['task']}, round {origin['round']})"
        print(task["task"], task["title"], verified, task["review_rounds"], task["last_review_verdict"],
              task["tokens_billable"], task["merge_commit"], task.get("method") or "-", task.get("by") or "-", sep="\t")
    if view.get("warning"):
        print(view["warning"])
    print(open_issues.summary(view))
    print("Commits" + (" (newest 200)" if view["truncated"] else ""))
    for commit in view["commits"]:
        print(f"{commit['sha']}  {commit['subject']}")
    print(f"Files changed: {view['files_changed']}\n{view['diffstat']}")
    print("Ready: " + ("yes" if view["ready"] else "no"))
    for reason in view["blocking"]:
        print(f"Blocked: {reason}")
    if view["incomplete"]:
        print("Incomplete: " + ", ".join(view["incomplete"]))


def _print_explanation(entry: dict[str, Any]) -> None:
    print(f"  {entry['summary']}")
    if entry["log"]:
        print(f"  Log: {entry['log']}")
    for suggestion in entry["commands"]:
        prefix = "[human only] " if suggestion["human_only"] else ""
        print(f"  {prefix}{suggestion['command']}")


def _ask(expected: str, action: str, window: approval_request.Window | None = None) -> None:
    if window:
        window.check_pending()
    try:
        confirm.require_person(f"Type {expected} to {action}: ", expected)
    except confirm.Declined as exc:
        outcome = {"approve": "approved", "merge": "merged", "accept": "accepted",
                   "start": "started", "resume": "resumed"}[action]
        raise confirm.Declined(f"not {outcome}: {exc}") from exc
    if window:
        window.begin()


def _milestone_event(config: Config, args: argparse.Namespace) -> None:
    directory = autopilot.run_directory(config, args.project, args.goal)
    EventLog(directory / "events.jsonl", args.goal).append(
        "human", by="cli", action=args.autopilot_command, requested=True,
    )


def _autopilot_command(config: Config, store: TaskStore, args: argparse.Namespace,
                       window: approval_request.Window | None = None) -> int:
    action = args.autopilot_command
    if action in {"show", "accept"}:
        branch = integration.milestone_branch(config, args.project, args.goal)
        view = integration.acceptance(config, store, args.project, branch)
        if action == "show" and args.json:
            print(_json(view))
        else:
            _print_acceptance(view)
        if action == "show":
            return 0
        if not args.yes:
            kind = "partial milestone" if args.partial else "milestone"
            print(f"This accepts {kind} {view['milestone']} in {view['project']} and merges it into {view['base_branch']}.")
            _ask(args.goal, "accept", window)
        result = integration.accept(config, store, args.project, branch, by="cli", partial=args.partial)
        if window:
            _milestone_event(config, args)
        print(f"Merged {result['merge_commit']} in {result['merge_dir']}")
        for deleted in result["deleted_branches"]:
            print(f"Deleted branch {deleted}")
        for warning in result["warnings"]:
            print(f"Warning: {warning}", file=sys.stderr)
        return 0
    if action == "stop":
        directory = autopilot.stop(config, args.project)
        print(f"Stop requested for {directory}")
        return 0
    if action == "status":
        runs = autopilot.list_runs(config, args.project, explain_stops=True)
        for run in runs:
            if run["dead"]:
                run["status"] = "dead"
            if run["status"] in {"stopped", "completed"}:
                project = config.projects.get(run["project"])
                base = run.get("base_branch") or (project.base_branch if project else None)
                if not base:
                    continue
                branch = run["branch"]
                run["review_commands"] = [f"git log --oneline {base}..{branch}",
                                          f"git diff --stat {base}...{branch}"]
        if args.json:
            print(_json(runs))
        elif not runs:
            print("No autopilot runs.")
        else:
            for run in runs:
                parked = run.get("parked", {})
                attention = "  Parked: " + ", ".join(parked) if parked else ""
                print(f"{run['project']}/{run['milestone']}  {run['status']}  {run['branch']}{attention}")
                print(f"  current task: {run['current_task'] or '-'}  stop reason: {run['stop_reason'] or '-'}")
                if waiting := run.get("waiting"):
                    print(f"  waiting for {waiting['reason']} until {waiting['until']} (retry {waiting['attempt']})")
                if explanation := run.get("explanation"):
                    for task_id, entry in explanation["parked"].items():
                        print(f"  {task_id} ({parked[task_id]})")
                        _print_explanation(entry)
                    _print_explanation(explanation)
                for group in ("counters", "usage", "budgets"):
                    print(f"  {group}: " + ", ".join(f"{k}={v}" for k, v in run[group].items()))
                for command in run.get("review_commands", []):
                    print(f"  {command}")
        return 0
    if not args.yes:
        confirm.require_console(sys.stdout)
        print(autopilot.launch_preview(config, args.project, args.goal, action))
        _ask(args.goal, action, window)
    if args.foreground:
        state = autopilot.run(config, args.project, args.goal, mode=action,
                              launch=lambda record: _launch_driver(config, record))
        print(f"{state.project}/{state.milestone}  {state.branch}  {state.status}  {state.stop_reason}")
        return 0 if state.status == "completed" else 1
    directory, state = autopilot.launch_background(config, args.project, args.goal, resume=action == "resume")
    if window:
        _milestone_event(config, args)
    print(f"{directory}  branch={state.branch}  pid={state.pid}")
    return 0


def _planner_command(config: Config, store: TaskStore, args: argparse.Namespace) -> int:
    if args.planner_command == "review":
        review = planner.review_task(config, store, args.id)
        applied = None
        if args.apply:
            applied = planner.apply_review(config, store, args.id, review,
                                           launch=lambda candidate: _launch_driver(config, candidate))
        if args.json:
            output = asdict(review)
            if not review.categories:
                output.pop("categories")
            if not review.lesson:
                output.pop("lesson")
            if not review.open_issues:
                output.pop("open_issues")
            if not review.carried:
                output.pop("carried")
            if isinstance(applied, ops.Submitted):
                output["applied"] = _submission_fields(applied)
            elif applied is not None:
                output["applied"] = {"id": applied.id, "state": applied.state.value}
            print(_json(output))
        else:
            print(review.verdict)
            if review.comments:
                print(f"Comments:\n{review.comments}")
            if review.notes:
                print(f"Notes:\n{review.notes}")
            if review.open_issues:
                print(f"Open issues:\n{_json(review.open_issues)}")
            if review.carried:
                print(f"Carried answers:\n{_json(review.carried)}")
            print(f"Usage: {_json(asdict(review.usage))}")
            if isinstance(applied, ops.Submitted):
                _submitted(applied, False)
            elif applied is not None:
                print(f"{applied.id}: {applied.state.value}")
        return 0

    destination = planner.spec_path(config, args.project, args.id)
    project = config.project(args.project)
    plan = load_plan(project.plan_path)
    entry = next((entry for entry in plan.items if entry.id == args.id), None)
    title = args.title if args.title is not None else entry.title if entry else None
    if not title or not title.strip():
        raise planner.PlannerError(f"{args.id}: specify --title or add a title in {project.plan_path}")
    if args.write and not args.force and destination.exists():
        raise planner.PlannerError(f"{destination}: already exists (use --force to overwrite)")
    milestone = args.milestone if args.milestone is not None else entry.milestone if entry else None
    depends_on = (args.depends_on if args.depends_on is not None else entry.depends_on if entry else [])
    draft = planner.write_spec(config, args.project, args.id, title=title, milestone=milestone,
                               depends_on=depends_on, base_branch=args.base, goal=args.goal)
    if args.write:
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("w" if args.force else "x", encoding="utf-8") as stream:
                stream.write(draft.text)
        except FileExistsError as exc:
            raise planner.PlannerError(f"{destination}: already exists (use --force to overwrite)") from exc
        except OSError as exc:
            raise planner.PlannerError(f"{destination}: {exc}") from exc
        print(destination)
    else:
        print(draft.text, end="")
    return 0


def _sandbox_delete(config: Config, project: Project) -> SandboxDelete | None:
    return ops.sandbox_delete(config, project, worker_factory=get_worker)


def _approve(config: Config, store: TaskStore, task_id: str, args: argparse.Namespace,
             window: approval_request.Window | None = None) -> int:
    if not args.yes:
        confirm.require_console(sys.stdout)
    if args.dependencies:
        decision, stat = ops.dependency_preview(config, store, task_id)
        print(f"{task_id}: changed dependency inputs: {', '.join(decision.changed_inputs)}")
        print(stat)
        if not args.yes:
            project = store.load(task_id).meta["project"]
            print(f"This accepts the dependency changes for {task_id} in {project} and re-verifies the task.")
            _ask(task_id, "approve", window)
        submitted = ops.accept_dependencies(config, store, task_id, digest=decision.digest, by="cli",
                                            launch=lambda candidate: _launch_driver(config, candidate),
                                            run_schedule=schedule, requested=window is not None)
        _submitted(submitted, False)
        return 0
    preview = ops.approval_preview(config, store, task_id, mark_merged=args.mark_merged, commit=args.commit)
    if not args.yes:
        print(f"{task_id}: {preview.title}\nBranch: {preview.branch} → {preview.base_branch} ({preview.merge_method})")
        print(preview.diffstat)
    for finding in preview.findings:
        print(f"Approval permits · {finding.text}")
    if not args.yes:
        if args.mark_merged:
            print(f"This marks {task_id} in {preview.project} as already merged into {preview.base_branch}.")
        else:
            merge = f" and merges it into {preview.base_branch}" if args.merge else ""
            print(f"This approves {task_id} in {preview.project}{merge}.")
        _ask(task_id, "approve", window)
    result = ops.approve(config, store, task_id, merge=args.merge, mark_merged=args.mark_merged,
                         commit=args.commit, keep_worktree=args.keep_worktree, message=args.message,
                         permits=preview.permits, by="cli", requested=window is not None,
                         services=ops.ApprovalServices(export_commit_patch, remove_worktree,
                                                       write_task_note, _sandbox_delete))
    if result.marked_merged:
        print(f"Commit: {result.commit}\nMarked merged")
    else:
        print(f"Commit: {result.commit}\nPatch: {result.patch}")
        if result.merged:
            print(f"Merged: {result.merge_commit}" + (f" in {result.merge_dir}" if result.merge_dir else ""))
        else:
            print(f"Approved. Run: orch merge {task_id}\nMerge directory: {preview.merge_dir}")
    print(f"Merge method: {result.merge_method}\nBranch deleted: {result.branch_deleted}")
    return 0


def _merge(config: Config, store: TaskStore, task_id: str, args: argparse.Namespace) -> int:
    if not args.yes:
        confirm.require_console(sys.stdout)
    preview = ops.merge_preview(config, store, task_id)
    print(f"{task_id}: {preview.branch} → {preview.base_branch} ({args.method or preview.merge_method})")
    print(f"Merge directory: {preview.merge_dir} (on {preview.current_branch or 'detached HEAD'})")
    if preview.not_ready_reason:
        print(preview.not_ready_reason)
    print(preview.diffstat)
    if not args.yes:
        project = store.load(task_id).meta["project"]
        print(f"This merges {task_id} in {project} into {preview.base_branch}.")
        _ask(task_id, "merge")
    result = ops.merge(config, store, task_id, method=args.method, by="cli")
    print(f"Merged: {result.merge_commit} in {result.merge_dir}")
    return 0


def _clean(config: Config, record: TaskRecord, args: argparse.Namespace) -> int:
    if record.meta.get("integrating") is not None:
        raise StoreError(f"{record.id}: integration in progress, resume the run first")
    if record.state not in TERMINAL and record.state != State.APPROVED:
        raise StoreError(f"{record.id}: cannot clean state {record.state.value}")
    project = config.project(record.meta["project"])
    branch = record.meta.get("branch")
    path = record.meta.get("worktree")
    # A queued task can have a proposed branch name before it ever creates a worktree.
    delete_branch = (record.meta.get("base_commit") and branch and not record.meta.get("branch_deleted")
                     and (args.delete_branch or record.meta.get("branch_delete_pending")))
    if delete_branch:
        ops.check_branch_deletion(project, record)
    if path and Path(path).exists():
        wt = Worktree(project.repo, Path(path), branch, record.meta["base_commit"], True)
        remove_worktree(wt, sandbox_delete=_sandbox_delete(config, project))
    elif path:
        git(["worktree", "prune"], project.repo)
    record.update(worktree_removed=True, cleanup_pending=False)
    if delete_branch:
        ops.delete_task_branch(project, record)
    try:
        (record.dir / "report.md").write_text(ops.task_report(record), encoding="utf-8")
    except OSError as exc:
        raise StoreError(f"{record.dir / 'report.md'}: {exc}") from exc
    print(f"{record.id}: cleaned")
    return 0


def _spawn_server(command: Sequence[str], log: BinaryIO) -> subprocess.Popen[bytes]:
    return spawn_breakaway(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **background_options())


_RESTART_TIMEOUT = 30.0
_SCHEDULE_INTERVAL = 5.0


def _server_argv(config: Config, command: str, host: str, port: int, interval: float,
                 headless: bool, *positional: str) -> list[str]:
    argv = [console_python(), "-m", "orch.cli", "--config", str(config.path.resolve()),
            "server", command, *positional, "--host", host, "--port", str(port),
            "--schedule-interval", str(interval)]
    if headless:
        argv.append("--headless")
    return argv


def _start_server(config: Config, host: str, port: int, interval: float, *, headless: bool = False) -> int:
    data_dir = config.server.data_dir
    if state := read_state(data_dir):
        print(f"orch server already running: {state.url} (pid {state.pid})")
        return 0
    log_path = data_dir / "logs" / "server.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = _server_argv(config, "run", host, port, interval, headless)
    with log_path.open("ab") as log:
        try:
            child = _spawn_server(command, log)
        except OSError as exc:
            log.write(f"Cannot launch orch server: {exc}\n".encode("utf-8"))
            child = None

    deadline = time.monotonic() + 15
    while child is not None and time.monotonic() < deadline:
        state = read_state(data_dir)
        if state:
            # Windows venv launchers can forward to a child interpreter.
            try:
                ours = state.pid == child.pid or (sys.platform == "win32" and
                                                  psutil.Process(state.pid).ppid() == child.pid)
            except psutil.NoSuchProcess:
                continue
            if ours:
                print(f"orch server started: {state.url} (pid {state.pid})")
            else:
                print(f"orch server already running: {state.url} (pid {state.pid})")
            return 0
        if child.poll() is not None:
            break
        time.sleep(0.05)
    return 2


def _server_failure(data_dir: Path, action: str) -> int:
    log_path = data_dir / "logs" / "server.log"
    print(f"orch server failed to {action}; last lines of {log_path}:", file=sys.stderr)
    with log_path.open(encoding="utf-8-sig", errors="replace") as log:
        print("".join(deque(log, maxlen=20)), end="", file=sys.stderr)
    return 2


def spawn_restart(config: Config, state: ServerState, *, host: str | None = None, port: int | None = None,
                  interval: float | None = None, headless: bool = False) -> subprocess.Popen[bytes]:
    """Start the detached waiter before requesting shutdown of the current server."""
    if port is None:
        port = state.port
    if interval is None:
        interval = state.schedule_interval if state.schedule_interval is not None else _SCHEDULE_INTERVAL
    if host is None:
        host = state.host
    command = _server_argv(config, "_restart", host, port, interval,
                           headless or state.headless, str(state.pid), str(state.pid_created))
    log_path = config.server.data_dir / "logs" / "server.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as log:
        try:
            return _spawn_server(command, log)
        except OSError as exc:
            log.write(f"Cannot launch orch restart helper: {exc}\n".encode("utf-8"))
            raise


def _restart_server(config: Config, pid: int, created: float, host: str, port: int,
                    interval: float, headless: bool) -> int:
    data_dir = config.server.data_dir
    deadline = time.monotonic() + _RESTART_TIMEOUT
    try:
        while live_process(pid, created) is not None or read_state(data_dir) is not None:
            if time.monotonic() >= deadline:
                raise ServerError(f"timed out waiting for the old server (pid {pid}) to exit")
            time.sleep(0.05)
        if _start_server(config, host, port, interval, headless=headless) == 0:
            return 0
        raise ServerError("replacement server failed to start")
    except (ServerError, OSError, psutil.Error) as exc:
        reason = f"orch server restart failed: {exc}"
        log_path = data_dir / "logs" / "server.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as log:
                print(reason, file=log)
        finally:
            winfocus.show_restart_error(reason, log_path)
        return 2


def _request_stop(data_dir: Path, state: ServerState) -> None:
    current = read_state(data_dir)
    if current and (current.pid, current.pid_created) == (state.pid, state.pid_created):
        (data_dir / "server.stop").touch()


def _stop_server(data_dir: Path, timeout: float) -> int:
    if not math.isfinite(timeout) or timeout < 0:
        raise ServerError("--timeout must be finite and nonnegative")
    state = read_state(data_dir)
    process = state.process() if state else None
    if state is None or process is None:
        print("orch server is not running")
        return 0
    stop_file = data_dir / "server.stop"
    _request_stop(data_dir, state)
    deadline = time.monotonic() + timeout
    while read_state(data_dir) == state:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            try:
                process.kill()
                process.wait(timeout=5)
            except psutil.NoSuchProcess:
                break
            stop_file.unlink(missing_ok=True)
            print(f"orch server killed after timeout (pid {state.pid})")
            return 0
        time.sleep(min(0.05, remaining))
    print(f"orch server stopped (pid {state.pid})")
    return 0


def _server_status(data_dir: Path, as_json: bool) -> int:
    state = read_state(data_dir)
    if state is None:
        print(_json({"running": False}) if as_json else "orch server is not running")
        return 3
    connection = http.client.HTTPConnection(state.host, state.port, timeout=2)
    try:
        connection.request("GET", "/api/v1/server", headers={"Host": urlsplit(state.url).netloc})
        response = connection.getresponse()
        if response.status != 200:
            raise ServerError(f"{state.url}api/v1/server: HTTP {response.status}")
        status = json.load(response)
    finally:
        connection.close()
    status["config"] = state.config
    print(_json(status) if as_json else "\n".join(f"{key}: {value}" for key, value in status.items()))
    return 0


def _server_autostart(config: Config, action: str) -> int:
    if action == "enable":
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        command = subprocess.list2cmdline([str(pythonw) if pythonw.is_file() else sys.executable,
                                           "-m", "orch.cli", "--config", str(config.path.resolve()),
                                           "server", "start"])
        args = ["/Create", "/SC", "ONLOGON", "/RL", "LIMITED", "/F", "/TN", "orch-server", "/TR", command]
    elif action == "disable":
        args = ["/Delete", "/F", "/TN", "orch-server"]
    else:
        args = ["/Query", "/TN", "orch-server"]
    result = subprocess.run([programs.require("schtasks"), *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace")
    print(result.stdout, end="", file=sys.stderr if result.returncode else sys.stdout)
    return 2 if result.returncode else 0


def _server_command(config: Config, args: argparse.Namespace) -> int:
    from orch.web import server

    alias = args.command == "serve"
    command = "run" if alias else args.server_command
    if command == "autostart":
        return _server_autostart(config, args.action)
    if command == "status":
        return _server_status(config.server.data_dir, args.json)
    if command == "stop":
        return _stop_server(config.server.data_dir, args.timeout)
    if command == "restart":
        data_dir = config.server.data_dir
        state = read_state(data_dir, restart_defaults=config.server)
        if state is not None:
            try:
                helper = spawn_restart(config, state, host=args.host, port=args.port,
                                       interval=args.schedule_interval, headless=args.headless)
            except OSError:
                return _server_failure(data_dir, "restart")
            _request_stop(data_dir, state)
            if helper.wait() == 0 and (replacement := read_state(data_dir)):
                print(f"orch server restarted: {replacement.url} (pid {replacement.pid})")
                return 0
            return _server_failure(data_dir, "restart")
        command = "start"
    host = config.server.host if args.host is None else args.host
    port = config.server.port if args.port is None else args.port
    interval = _SCHEDULE_INTERVAL if args.schedule_interval is None else args.schedule_interval
    if command == "_restart":
        return _restart_server(config, args.old_pid, args.old_pid_created, host, port, interval, args.headless)
    if command == "start":
        if _start_server(config, host, port, interval, headless=args.headless):
            return _server_failure(config.server.data_dir, "start")
        return 0
    if alias:
        server.serve(config, host=host, port=port, open_browser=args.open,
                     schedule_interval=0 if args.no_schedule else interval)
        return 0
    tray = config.server.tray and not args.headless
    if tray:
        from orch.tray import check_dependencies

        try:
            check_dependencies()
        except ImportError:
            print("orch server is running headless. Run scripts/install.ps1 to install tray support.",
                  file=sys.stderr)
            tray = False
        except Exception as exc:
            print(f"orch server: cannot initialize tray: {exc}; running headless", file=sys.stderr)
            tray = False
    return server.run_server(config, host=host, port=port, schedule_interval=interval,
                             open_browser=args.open, tray=tray)


def _quota_text(quota: RemainingQuota | None) -> str:
    if quota is None:
        return "unknown"
    parts = []
    for window in quota.windows:
        used = f"{window.used_percent}%" if window.used_percent is not None else "unknown"
        reset = window.resets_at.isoformat() if window.resets_at else "unknown"
        length = f" ({window.duration_mins} min)" if window.duration_mins else ""
        parts.append(f"{window.name}{length} {used} used, resets {reset}")
    if not parts:
        parts.append("no windows")
    credits = quota.credits
    if credits is None:
        parts.append("credits unknown")
    else:
        def flag(value: bool | None) -> str:
            return "unknown" if value is None else str(value).lower()

        parts.append(f"credits {credits.balance or 'unknown'}, has_credits={flag(credits.has_credits)}, "
                     f"unlimited={flag(credits.unlimited)}")
    return " | ".join(parts)


def _quota_command(config: Config, args: argparse.Namespace) -> int:
    directory = config.server.data_dir
    if args.clear is not None:
        try:
            cleared = clear_worker(directory, args.clear)
        except OSError as exc:
            print(f"Could not clear quota block for {args.clear}: {exc}", file=sys.stderr)
            return 1
        note = ("The next check will pause again if the window is still full. "
                "Set use_credits: true to allow credits at the 100% limit.")
        if args.json:
            print(_json(dict(worker=args.clear, cleared=cleared, note=note)))
        else:
            print(f"{'Cleared' if cleared else 'No'} quota block for {args.clear}.")
            print(note)
        return 0
    quotas = {name: configured_worker(settings).remaining_quota() for name, settings in config.workers.items()}
    blocks = worker_blocks(directory, datetime.now().astimezone())
    if args.json:
        workers = {
            name: dict(use_credits=config.workers[name].use_credits,
                       remaining_quota=asdict(quota) if quota is not None else None)
            for name, quota in quotas.items()
        }
        print(json.dumps(dict(blocks=[asdict(block) for block in blocks], workers=workers),
                         ensure_ascii=False, indent=2, default=datetime.isoformat))
        return 0
    if blocks:
        print("WORKER\tUNTIL\tTASK\tMESSAGE")
        for block in blocks:
            message = " ".join(block.message.split())
            print(f"{block.worker}\t{block.until.isoformat()}\t{block.task}\t{message}")
    else:
        print("No worker quota blocks.")
    print("WORKER\tUSE_CREDITS\tREMAINING QUOTA")
    for name, quota in quotas.items():
        print(f"{name}\t{str(config.workers[name].use_credits).lower()}\t{_quota_text(quota)}")
    return 0


def _doctor_table(report: DoctorReport) -> None:
    print("CHECK\tSTATUS\tDURATION\tDETAIL")
    for check in report.checks:
        duration = "-" if check.duration_s is None else f"{check.duration_s:.2f}s"
        print(f"{check.name}\t{check.status}\t{duration}\t{check.detail}")
    print("Capabilities: " + json.dumps(report.capabilities))


def _project_command(config: Config, args: argparse.Namespace) -> int:
    from orch.config_doc import ConfigDoc, ConfigFile
    from orch.locks import read_bytes_with_retry
    from orch import project_setup as setup
    from orch.worktree import verify_base_branch

    try:
        doc: ConfigFile = ConfigDoc.load(config.path)
    except ImportError as exc:
        if not exc.name or exc.name.split(".")[0] != "ruamel":
            raise
        if args.project_command != "add" or config.projects or not home.is_home_config(config.path):
            raise ConfigError("orch project needs ruamel.yaml. Run scripts/install.ps1 or uv sync in a clone.") from exc
        doc = ConfigFile(config.path.resolve(), read_bytes_with_retry(config.path))

    name = args.name
    setup.validate_name(name, config.projects)
    branch = None
    if args.project_command == "new":
        branch = args.branch
        repo = setup.new_repo_target(args.path, name, branch)
        base = args.base if args.base is not None else branch
        if base != branch:
            raise ConfigError(f"base_branch must match initial branch {branch!r}")
        guesses = [setup.BuildGuess("none")]
    else:
        info = setup.inspect_repo(args.repo)
        if not info.is_git:
            raise ConfigError(f"{args.repo}: expected a git work tree")
        repo = info.root
        base = args.base if args.base is not None else info.default_branch
        if base is None:
            raise ConfigError(f"{repo}: no local base branch")
        verify_base_branch(repo, base)
        guesses = setup.detect_build(repo)
    choices = {guess.system: guess for guess in guesses}
    choices["none"] = setup.BuildGuess("none")
    if args.build_system != "auto" and args.build_system not in choices:
        raise ConfigError(f"--build-system: choose auto or one of {', '.join(choices)}")
    guess = guesses[0] if args.build_system == "auto" else choices[args.build_system]
    overrides: dict[str, Any] = {}
    if args.worktree_root is not None:
        overrides["worktree_root"] = args.worktree_root.expanduser().resolve()
    if args.build is not None:
        overrides["build"] = {**(guess.build or {"error_parser": "none"}), "cmd": args.build}
    if args.test:
        tests = []
        for value in args.test:
            test_name, sep, cmd = value.partition("=")
            if not sep or not test_name.strip() or not cmd.strip():
                raise ConfigError("--test requires NAME=CMD")
            tests.append(dict(name=test_name, cmd=cmd))
        overrides["tests"] = tests
    snippet = setup.project_snippet(name, repo, base, guess, config_path=config.path, **overrides)
    if args.no_scaffold and home.is_home_config(config.path):
        snippet.pop("standing_rules", None)
    text = setup.preview_project(doc, name, snippet)
    pending = [] if args.no_scaffold else setup.pending_planning(config.path, name, snippet.get("planning_dir"))
    preview_out = sys.stderr if args.json else sys.stdout
    reviewed = onboarding.reviewed_edits(doc, text)
    if reviewed.projects:
        print(reviewed.diff, file=preview_out)
    else:
        print(yaml.safe_dump({"projects": {name: snippet}}, sort_keys=False), end="", file=preview_out)
    if pending:
        print("Planning paths to create:", *pending, sep="\n", file=preview_out)
    if not args.yes:
        confirm.require_console(preview_out)
        action = "Create and register" if branch else "Register"
        print(f"{action} project {name} in {doc.path}.", file=preview_out)
        print("Save this project? [y/N] ", end="", file=preview_out, flush=True)
        if sys.stdin.readline().strip().lower() not in ("y", "yes"):
            raise ConfigError("Project addition cancelled")
    created = setup.save_project(doc, text, name, repo, base, initial_branch=branch, scaffold=not args.no_scaffold)
    reviewed.approve()
    report = None
    if args.doctor != "none":
        report = run_doctor(load_config(doc.path), name, build=args.doctor == "full")
    if args.json:
        print(_json(dict(project=name, snippet=snippet, created=list(map(str, created)),
                         doctor=asdict(report) if report else None)))
    else:
        print(f"Saved {name} in {doc.path}")
        if report:
            _doctor_table(report)
    return 3 if report and any(check.status == "fail" for check in report.checks) else 0


def _stats_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected a date in YYYY-MM-DD format")


def _stats_wall_time(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    rounded = round(seconds)
    minutes, remaining_seconds = divmod(abs(rounded), 60)
    hours, minutes = divmod(minutes, 60)
    duration = f"{hours}h{minutes:02d}m" if hours else f"{minutes}m{remaining_seconds:02d}s"
    return f"-{duration}" if rounded < 0 else duration


def _warn_skipped(skipped: list[str]) -> None:
    if skipped:
        print(f"warning: skipped {len(skipped)} task(s) with unreadable metadata: {', '.join(skipped)}",
              file=sys.stderr)


def _stats_command(config: Config, store: TaskStore, args: argparse.Namespace) -> int:
    if args.project is not None:
        config.project(args.project)
    skipped: list[str] = []
    if args.checks:
        checks = stats.collect_checks(store, project=args.project, since=args.since, skipped=skipped)
        _warn_skipped(skipped)
        if args.json:
            print(json.dumps({"checks": [asdict(row) for row in checks]}, ensure_ascii=False, indent=2))
        elif not checks:
            print("No checks.")
        else:
            print("PROJECT\tCHECK\tRUNS\tFAILURES\tFLAKY")
            for row in checks:
                print(row.project, row.check, row.runs, row.failures, row.flaky, sep="\t")
        return 0
    tasks = stats.collect(store, project=args.project, since=args.since, skipped=skipped)
    _warn_skipped(skipped)
    by = tuple((args.by or "profile,tag").split(","))
    groups = stats.aggregate(tasks, by)
    total = stats.totals(tasks)
    if args.json:
        print(json.dumps({"by": list(by), "groups": [asdict(group) for group in groups], "total": asdict(total)},
                         ensure_ascii=False, indent=2, allow_nan=False))
    elif not tasks:
        print("No tasks.")
    else:
        settings_header = ["MODEL / EFFORT"] if total.model_settings else []
        print("\t".join([*(column.upper() for column in by), "TASKS", "MERGED", "REJECT%",
                         "TOKENS/MERGED", "WALL/MERGED", "TURNS/MERGED", *settings_header]))
        for group in [*groups, total]:
            key = [group.key[column] for column in by] if group.key else ["TOTAL"] + [""] * (len(by) - 1)
            rate = "-" if group.rejection_rate is None else f"{group.rejection_rate:.0%}"
            tokens = "-" if group.tokens_per_merged is None else str(round(group.tokens_per_merged))
            turns = "-" if group.turns_per_merged is None else f"{group.turns_per_merged:.1f}"
            row = [*key, str(group.tasks), str(group.merged), rate, tokens,
                   _stats_wall_time(group.wall_s_per_merged), turns]
            if settings_header:
                row.append(", ".join(f"{m} / {e}" for m, e in group.model_settings) or "-")
            print("\t".join(row))
    return 0


def _issues_command(config: Config, store: TaskStore, args: argparse.Namespace) -> int:
    warnings: list[str] = []
    if args.project == "close" and args.issue_id:
        if args.reason is None or args.milestone or args.all or args.json:
            raise StoreError("Use orch issues close ID --reason TEXT [--by NAME]")
        print(ops.close_issue(config, store, args.issue_id, reason=args.reason,
                              by=args.by if args.by is not None else "claude", warnings=warnings))
    else:
        if args.issue_id or args.reason is not None or args.by is not None:
            raise StoreError("Use orch issues PROJECT [--milestone ID] [--all] [--json]")
        project = config.project(args.project)
        records = open_issues.scan(store, project.name, warnings)
        if args.milestone:
            plan = load_plan(project.plan_path)
            if plan.project != project.name:
                raise PlanError(f"{project.plan_path}: expected project {project.name}")
            issues = open_issues.for_milestone(records, plan, args.milestone, warnings=warnings)
        else:
            issues = open_issues.collect(records, warnings=warnings)
        rows = [issue.row() for issue in issues if args.all or not issue.closure]
        if args.json:
            print(_json(rows))
        else:
            print("ID\tTarget\tStatus\tText\tClosed by\tReason\tHandled by")
            for row in rows:
                print(row["id"], row["target"] or "-", row["status"], json.dumps(row["text"], ensure_ascii=False),
                      row.get("closed_by") or "-", row.get("reason") or "-", row.get("handled_by") or "-", sep="\t")
    for warning in warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    return 0


def _rejections_command(config: Config, store: TaskStore, args: argparse.Namespace) -> int:
    project = config.project(args.project)
    path = project.standing_rules
    if args.append_rules and path is None:
        raise ConfigError(f"{config.path}: projects.{project.name}.standing_rules is not configured")
    rules = b""
    try:
        if path is not None:
            try:
                rules = path.read_bytes()
            except FileNotFoundError:
                pass
        existing = rules.decode("utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc

    skipped: list[str] = []
    tasks = stats.collect(store, project=project.name, since=args.since, skipped=skipped)
    _warn_skipped(skipped)
    summaries = rejections.summarize(tasks, min_tasks=args.min_tasks)
    suggestions = rejections.suggest_rules(summaries, existing)
    if args.append_rules and path is not None:
        if suggestions:
            encoding = "utf-8-sig" if rules.startswith(BOM_UTF8) else "utf-8"
            try:
                path.write_bytes(rejections.insert_rules(existing, suggestions).encode(encoding))
            except (OSError, UnicodeError) as exc:
                raise ConfigError(f"{path}: {exc}") from exc

    if args.json:
        print(_json({
            "project": project.name,
            "since": args.since.isoformat() if args.since is not None else None,
            "min_tasks": args.min_tasks,
            "categories": [asdict(summary) for summary in summaries],
            "suggested_rules": suggestions,
        }))
    elif not summaries:
        print("No rejections.")
    else:
        print("CATEGORY\tREJECTIONS\tTASKS\tRECURRING")
        for summary in summaries:
            print(summary.category, summary.rejections, len(summary.tasks),
                  "yes" if summary.recurring else "-", sep="\t")
        if suggestions:
            print("Suggested standing rules:")
            for lesson in suggestions:
                print(f"- {lesson}")
        else:
            print("Suggested standing rules: none")
    if args.append_rules:
        print(f"Added {len(suggestions)} rules to {path}", file=sys.stderr if args.json else sys.stdout)
    return 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="orch")
    parser.add_argument("--version", action="version", version=f"orch {__version__}")
    parser.add_argument("--config", type=Path)
    commands = parser.add_subparsers(dest="command")
    alias = "alias of `orch server run --headless`"
    web = commands.add_parser("serve", help=alias, description=alias)
    web.add_argument("--no-schedule", action="store_true")
    server = commands.add_parser("server", help="Manage the orchestrator server")
    server_commands = server.add_subparsers(dest="server_command", required=True,
                                            metavar="{run,start,restart,stop,status,autostart}")
    foreground = server_commands.add_parser("run", help="Run the server in the foreground")
    start = server_commands.add_parser("start", help="Start the server in the background")
    restart = server_commands.add_parser("restart", help="Restart the server in the background")
    helper = server_commands.add_parser("_restart")
    helper.add_argument("old_pid", type=int)
    helper.add_argument("old_pid_created", type=float)
    for command in (foreground, start, restart, helper, web):
        command.add_argument("--host")
        command.add_argument("--port", type=int)
        command.add_argument("--schedule-interval", type=float)
    for command in (foreground, start, restart, helper):
        command.add_argument("--headless", action="store_true")
    for command in (foreground, web):
        command.add_argument("--open", action="store_true")
    stop = server_commands.add_parser("stop", help="Stop the server")
    stop.add_argument("--timeout", type=float, default=10)
    server_status = server_commands.add_parser("status", help="Show server and scheduler status")
    server_status.add_argument("--json", action="store_true")
    autostart = server_commands.add_parser("autostart", help="Manage the Windows logon task")
    autostart.add_argument("action", choices=("enable", "disable", "status"))
    for command in (server, foreground, start, restart, helper, stop, server_status, autostart, web):
        command.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    guidance = commands.add_parser("guide", help="Show the next steps for the current checkout")
    guidance.add_argument("--json", action="store_true")
    init = commands.add_parser("init", help="Register this Git repository in the home configuration")
    init.add_argument("--name")
    init.add_argument("--base")
    propose = commands.add_parser("propose", help="Validate and stage a project setup for human review")
    propose.add_argument("file", type=Path)
    project = commands.add_parser("project", help="Add a repository to the configuration")
    project_commands = project.add_subparsers(dest="project_command", required=True)
    add = project_commands.add_parser("add", help="Configure an existing Git work tree")
    add.add_argument("--repo", type=Path, required=True)
    new = project_commands.add_parser("new", help="Create and configure an empty Git repository")
    new.add_argument("--path", type=Path, required=True, metavar="PARENT_DIR")
    new.add_argument("--branch", default="main")
    for command in (add, new):
        command.add_argument("name")
        command.add_argument("--base")
        command.add_argument("--worktree-root", type=Path)
        command.add_argument("--build-system", default="auto")
        command.add_argument("--build")
        command.add_argument("--test", action="append", metavar="NAME=CMD")
        command.add_argument("--no-scaffold", action="store_true")
        command.add_argument("--doctor", choices=("quick", "full", "none"))
        command.add_argument("--yes", action="store_true")
        command.add_argument("--json", action="store_true")
        command.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    agents = commands.add_parser("setup", help="Set up agents for this user")
    agents.add_argument("--remove", action="store_true", help="Remove unchanged additions made by setup")
    agents.add_argument("--dry-run", action="store_true", help="List changes without writing")
    agents.add_argument("--yes", action="store_true", help="Skip the setup question")
    update = commands.add_parser("upgrade", help="Update a uv tool installation")
    update.add_argument("--source", help="Wheel file or URL instead of the latest GitHub release")
    setup = commands.add_parser("setup-claude", help="Install the Claude workflow and approval guard")
    setup.add_argument("target", type=Path)
    setup.add_argument("--project", required=True)
    setup.add_argument("--tasks-dir", type=Path)
    setup.add_argument("--shared", action="store_true")
    setup.add_argument("--dry-run", action="store_true")
    setup_agy_cmd = commands.add_parser("setup-agy", help="Install the Antigravity workflow and approval guard")
    setup_agy_cmd.add_argument("target", type=Path)
    setup_agy_cmd.add_argument("--project", required=True)
    setup_agy_cmd.add_argument("--tasks-dir", type=Path)
    setup_agy_cmd.add_argument("--dry-run", action="store_true")
    run = commands.add_parser("run", help="Run a task in the foreground")
    run.add_argument("task", type=Path)
    run.add_argument("--profile")
    doctor = commands.add_parser("doctor", help="Probe sandbox build and test capabilities")
    doctor.add_argument("project", nargs="?")
    doctor.add_argument("--profile")
    doctor.add_argument("--no-build", action="store_true")
    doctor.add_argument("--keep-worktree", action="store_true")
    doctor.add_argument("--json", action="store_true")
    status = commands.add_parser("status", help="Show stored task status")
    status.add_argument("id", nargs="?")
    status.add_argument("--json", action="store_true")
    progress = commands.add_parser("progress", help="Show derived project progress")
    progress.add_argument("project", nargs="?")
    progress.add_argument("--json", action="store_true")
    stats_parser = commands.add_parser("stats", help="Show task statistics by profile and tag")
    stats_parser.add_argument("--project", metavar="NAME")
    stats_parser.add_argument("--since", type=_stats_date, metavar="YYYY-MM-DD")
    grouping = stats_parser.add_mutually_exclusive_group()
    grouping.add_argument("--by", choices=("profile", "tag", "profile,tag"))
    grouping.add_argument("--checks", action="store_true", help="Count runs, failures and flaky passes by check")
    stats_parser.add_argument("--json", action="store_true")
    rejection_parser = commands.add_parser("rejections", help="Show recurring review rejections and suggested rules")
    rejection_parser.add_argument("project", nargs="?", metavar="PROJECT")
    rejection_parser.add_argument("--since", type=_stats_date, metavar="YYYY-MM-DD")
    rejection_parser.add_argument("--min-tasks", type=int, default=2, metavar="N")
    rejection_parser.add_argument("--json", action="store_true")
    rejection_parser.add_argument("--append-rules", action="store_true")
    handoff = commands.add_parser("handoff", help="Render a project handoff briefing")
    handoff.add_argument("project", nargs="?")
    handoff.add_argument("--recent", type=int, default=5)
    handoff.add_argument("-o", type=Path)
    gantt = commands.add_parser("gantt", help="Export project progress")
    gantt.add_argument("project", nargs="?")
    gantt.add_argument("--format", choices=("mermaid", "csv", "json"), required=True)
    gantt.add_argument("--dialect", choices=("generic", "jira"))
    gantt.add_argument("-o", type=Path)
    gantt.add_argument("--write", action="store_true")
    plan = commands.add_parser("plan", help="Manage project plans")
    plan_commands = plan.add_subparsers(dest="plan_command", required=True)
    plan_import = plan_commands.add_parser("import", help="Merge a generic CSV into a plan")
    plan_import.add_argument("file", type=Path)
    plan_import.add_argument("--project", required=True)
    plan_import.add_argument("--dry-run", action="store_true")
    commands.add_parser("report", help="Print a task report").add_argument("id")
    pack = commands.add_parser("pack", help="Print and save a review document")
    pack.add_argument("id")
    pack.add_argument("--for", choices=["review"], required=True)
    pack.add_argument("--author-summary", action="store_true")
    diff_parser = commands.add_parser("diff", help="Show changes against the task base")
    diff_parser.add_argument("id")
    diff_parser.add_argument("--stat", action="store_true")
    commands.add_parser("abort", help="Abandon a task").add_argument("id")
    reopen = commands.add_parser("reopen", help="Queue a failed task again, reusing its worktree if it already started")
    reopen.add_argument("id")
    reopen.add_argument("--profile", metavar="NAME")
    reopen.add_argument("--reason", default="")
    reopen.add_argument("--json", action="store_true")
    submit = commands.add_parser("submit", help="Submit a task to a background driver")
    submit.add_argument("task", type=Path)
    submit.add_argument("--profile")
    submit.add_argument("--base", metavar="BRANCH")
    submit.add_argument("--json", action="store_true")
    submit.add_argument("--ignore-deps", action="store_true")
    quota = commands.add_parser("quota", help="Show worker usage and quota blocks or clear a block")
    quota.add_argument("--json", action="store_true")
    quota.add_argument("--clear", metavar="WORKER")
    scheduling = commands.add_parser("schedule", help="Start waiting tasks in available worker slots")
    scheduling.add_argument("--json", action="store_true")
    wait = commands.add_parser("wait", help="Wait for a task state")
    wait.add_argument("id")
    wait.add_argument("--until", default="awaiting_review")
    wait.add_argument("--timeout", type=float)
    wait.add_argument("--interval", type=float, default=2)
    wait.add_argument("--json", action="store_true")
    issues = commands.add_parser("issues", help="List project issues or close one with a reason")
    issues.add_argument("project", nargs="?", metavar="PROJECT|close")
    issues.add_argument("issue_id", nargs="?", metavar="ID")
    issues.add_argument("--milestone")
    issues.add_argument("--all", action="store_true")
    issues.add_argument("--json", action="store_true")
    issues.add_argument("--reason")
    issues.add_argument("--by")
    review = commands.add_parser("review", help="Pass a task or request changes")
    review.add_argument("id")
    verdict = review.add_mutually_exclusive_group(required=True)
    verdict.add_argument("--pass", dest="pass_review", action="store_true",
                         help="The reviewer has no objection. A pass permits no violations.")
    verdict.add_argument("--request-changes", type=Path)
    review.add_argument("--by", default="claude")
    review.add_argument("--json", action="store_true")
    review.add_argument("--notes", type=Path)
    review.add_argument("--open-issues", type=Path, metavar="FILE",
                        help="YAML or JSON list of notes for later tasks (with --pass)")
    review.add_argument("--carried", type=Path, metavar="FILE",
                        help="YAML or JSON list of answers to received issues (with --pass)")
    review.add_argument("--category", action="append", metavar="NAME", help="Repeat or give comma-separated names")
    review.add_argument("--lesson", metavar="TEXT")
    auto_parser = commands.add_parser("autopilot", help="Work through a milestone on its integration branch")
    auto_commands = auto_parser.add_subparsers(dest="autopilot_command", required=True)
    for action in ("start", "resume"):
        command = auto_commands.add_parser(action)
        command.add_argument("project", nargs="?")
        command.add_argument("--goal", required=True, metavar="MILESTONE")
        command.add_argument("--foreground", action="store_true")
        command.add_argument("--yes", action="store_true")
    for action in ("show", "accept"):
        command = auto_commands.add_parser(action)
        command.add_argument("project", nargs="?")
        command.add_argument("--goal", required=True, metavar="MILESTONE")
        if action == "show":
            command.add_argument("--json", action="store_true")
        else:
            command.add_argument("--partial", action="store_true")
            command.add_argument("--yes", action="store_true")
    auto_commands.add_parser("stop").add_argument("project", nargs="?")
    auto_status = auto_commands.add_parser("status")
    auto_status.add_argument("project", nargs="?")
    auto_status.add_argument("--json", action="store_true")
    planner_parser = commands.add_parser("planner", help="Draft a spec or review a task")
    planner_jobs = planner_parser.add_subparsers(dest="planner_command", required=True)
    planner_spec = planner_jobs.add_parser("spec", help="Draft one task specification")
    planner_spec.add_argument("project")
    planner_spec.add_argument("id", metavar="task-id")
    planner_spec.add_argument("--title")
    planner_spec.add_argument("--milestone")
    planner_spec.add_argument("--depends-on", action="extend", nargs="+", metavar="ID")
    planner_spec.add_argument("--base")
    planner_spec.add_argument("--goal")
    planner_spec.add_argument("--write", action="store_true")
    planner_spec.add_argument("--force", action="store_true")
    planner_review = planner_jobs.add_parser("review", help="Review one task")
    planner_review.add_argument("id")
    planner_review.add_argument("--apply", action="store_true")
    planner_review.add_argument("--json", action="store_true")
    request = commands.add_parser("request-approval", help="Ask a person in a new terminal and wait for the result")
    request.add_argument("--timeout", type=float, default=600, metavar="SECONDS")
    requests = request.add_subparsers(dest="kind", required=True)
    for kind in ("task", "dependencies", "setup", "milestone"):
        command = requests.add_parser(kind)
        command.add_argument("--timeout", type=float, default=argparse.SUPPRESS, metavar="SECONDS")
        if kind in {"task", "dependencies"}:
            command.add_argument("id")
            if kind == "task":
                command.add_argument("--merge", action="store_true")
        else:
            if kind == "milestone":
                command.add_argument("action", choices=("start", "resume", "accept"))
                command.add_argument("goal", metavar="MILESTONE")
            command.add_argument("project", nargs="?")
    approve = commands.add_parser("approve", help="Human approval: commit and optionally merge")
    approve.add_argument("id", nargs="?", metavar="ID_OR_PROJECT")
    approve.add_argument("--setup", action="store_true", help="Review project commands and run doctor")
    approve.add_argument("--dependencies", action="store_true", help="Accept changed prepare inputs and re-verify")
    approve.add_argument("--merge", action="store_true")
    approve.add_argument("--mark-merged", action="store_true")
    approve.add_argument("--commit")
    approve.add_argument("--keep-worktree", action="store_true")
    approve.add_argument("--message")
    approve.add_argument("--yes", action="store_true")
    merge = commands.add_parser("merge", help="Merge an approved task into its recorded base")
    merge.add_argument("id")
    merge.add_argument("--method", choices=MERGE_METHODS)
    merge.add_argument("--yes", action="store_true")
    tui = commands.add_parser("tui", help="Interactive task viewer")
    tui.add_argument("--project")
    clean = commands.add_parser("clean", help="Remove an approved or terminal task's worktree")
    clean.add_argument("id")
    clean.add_argument("--delete-branch", action="store_true")
    # No help entry, and omit the internal command from the choices metavar.
    commands.metavar = "{" + ",".join(commands.choices) + "}"
    commands.add_parser("_answer").add_argument("token")
    internal_auto = commands.add_parser("_autopilot")
    internal_auto.add_argument("project")
    internal_auto.add_argument("milestone")
    commands.add_parser("_drive").add_argument("id")
    args = parser.parse_args(argv)
    if args.command == "review" and args.pass_review and (args.category is not None or args.lesson is not None):
        review.error("--category and --lesson require --request-changes")
    if args.command == "rejections" and args.min_tasks < 1:
        rejection_parser.error("--min-tasks must be at least 1")
    if args.command == "approve":
        if args.setup and (args.dependencies or args.merge or args.mark_merged or args.keep_worktree
                           or args.commit is not None or args.message is not None):
            parser.error("--setup can only be combined with --yes")
        if not args.setup and args.id is None:
            parser.error("approve requires a task ID or --setup")
        if args.dependencies and (args.merge or args.mark_merged or args.keep_worktree
                                  or args.commit is not None or args.message is not None):
            parser.error("--dependencies can only be combined with --yes")
        if args.mark_merged and (args.merge or args.message is not None):
            parser.error("--mark-merged is mutually exclusive with --merge / --message")
        if args.commit is not None and not args.mark_merged:
            parser.error("--commit requires --mark-merged")
    return args


def _approve_setup(config: Config, args: argparse.Namespace, window: approval_request.Window | None = None) -> int:
    name = args.id if args.id is not None else _infer_project(config)
    while True:
        review = onboarding.review(config.path, name)
        print(review.summary)
        if window:
            window.check_pending()
        if args.yes:
            confirm.check_yes(review.config.approvals.allow_yes)
        else:
            confirm.require_person(f"Type {name} to approve setup: ", name)
        if review.apply(window.begin if window else None):
            break
        print("Configuration or proposal changed. Review the updated settings.")
    print(f"Approved setup for {name}. Running doctor on {review.project.base_branch}.")
    report = run_doctor(review.config, name, build=True)
    _doctor_table(report)
    return 1 if any(check.status == "fail" for check in report.checks) else 0


def _request_command(config: Config, args: argparse.Namespace) -> int:
    store = TaskStore(config.server.data_dir)
    if args.kind == "setup":
        project = args.project if args.project is not None else _infer_project(config)
        onboarding.review(config.path, project)
        command = ["approve", "--setup", "--", project]
    elif args.kind == "milestone":
        project = args.project if args.project is not None else _infer_project(config)
        if args.action == "accept":
            branch = integration.milestone_branch(config, project, args.goal)
            integration.check_acceptance(integration.acceptance(config, store, project, branch))
        else:
            autopilot.launch_preview(config, project, args.goal, args.action, preflight=True)
        command = ["autopilot", args.action, f"--goal={args.goal}", "--", project]
    else:
        if args.kind == "dependencies":
            ops.dependency_preview(config, store, args.id)
            flags = ["--dependencies"]
        else:
            preview = ops.approval_preview(config, store, args.id)
            if args.merge and preview.not_ready_reason:
                raise StoreError(preview.not_ready_reason)
            flags = ["--merge"] if args.merge else []
        record = store.load(args.id)
        if args.kind == "dependencies":
            ops.check_dependency_driver(record)
        command = ["approve", record.meta["id"], *flags]
    return approval_request.request(config, command, args.timeout)


def _answer_command(path: Path, command: list[str], window: approval_request.Window) -> None:
    config = load_config(path)
    if config.server.data_dir.resolve() / "approvals" != window.path.parent:
        raise ConfigError("server.data_dir changed since the approval request")
    args = _parse_args(command)
    store = TaskStore(config.server.data_dir)
    if args.command == "approve" and args.setup and not args.yes:
        _approve_setup(config, args, window)
    elif args.command == "approve" and not args.yes:
        _approve(config, store, args.id, args, window)
    elif args.command == "autopilot" and args.autopilot_command in {"start", "resume", "accept"} and not args.yes:
        _autopilot_command(config, store, args, window)
    else:
        raise approval_request.RequestError("Invalid approval command")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = _parse_args(argv)
    if args.command not in ("setup", "upgrade", "guide"):
        agent_setup.refresh_skills()
    if args.command == "_answer":
        return approval_request.answer(args.token, _answer_command)
    try:
        if args.command == "setup":
            agent_setup.setup(yes=args.yes, dry_run=args.dry_run, remove=args.remove)
            return 0
        if args.command == "upgrade":
            upgrade.upgrade(args.source)
            return 0
        if args.command == "init":
            try:
                project = onboarding.init(args.name, args.base)
            except (OSError, LockError) as exc:
                raise ConfigError(str(exc)) from exc
            config = load_config(home.home_config_path())
            print(guide.for_project(config, project)["text"])
            return 0
        if args.command == "gantt":
            if args.dialect is not None and args.format != "csv":
                raise PlanError("--dialect is only supported with --format csv")
            if args.write and args.format != "mermaid":
                raise PlanError("--write is only supported with --format mermaid")
        if (args.command == "server" and args.server_command == "autostart"
                and sys.platform != "win32"):
            print("autostart is only supported on Windows", file=sys.stderr)
            return 2
        if args.command == "tui":
            try:
                from orch.tui.app import OrchApp
            except ImportError as exc:
                if exc.name and exc.name.split(".")[0] != "textual":
                    raise
                print("orch tui needs textual. Run scripts/install.ps1 or uv sync in a clone.", file=sys.stderr)
                return 2
        try:
            setup_command = (args.command == "propose" or (args.command == "approve" and args.setup)
                             or (args.command == "request-approval" and args.kind == "setup"))
            path = args.config or os.environ.get("ORCH_CONFIG") or (
                home.home_config_path() if setup_command else _default_config_path())
        except home.NoConfigFound:
            if args.command == "guide":
                result = guide.current(None)
                print(_json(result) if args.json else result["text"])
                return 0
            if args.command is None:
                print("Run orch init in a project to begin, or add a Git repository with orch project add demo --repo .")
                return 0
            if args.command != "project" or args.project_command != "add":
                raise
            if args.yes:
                confirm.check_yes(False)
            confirm.require_console(sys.stderr if args.json else sys.stdout)
            path = home.create_home_config()
            if args.doctor is None and not (programs.resolve("codex") or programs.resolve("agy")):
                args.doctor = "none"
        config = load_config(path)
        if args.command == "guide":
            result = guide.current(config)
            print(_json(result) if args.json else result["text"])
            return 0
        if getattr(args, "yes", False):
            confirm.check_yes(config.approvals.allow_yes)
        if args.command == "propose":
            try:
                name = onboarding.proposal_project(config)
                for warning in onboarding.propose(config, name, args.file):
                    print(warning)
            except (OSError, LockError, UnicodeError) as exc:
                raise ConfigError(str(exc)) from exc
            print(guide.for_project(config, config.project(name))["text"])
            return 0
        if args.command == "approve" and args.setup:
            return _approve_setup(config, args)
        if args.command == "request-approval":
            try:
                return _request_command(config, args)
            except (OSError, LockError, ValueError) as exc:
                raise approval_request.RequestError(str(exc)) from exc
        if args.command is None:
            return _overview(config)
        if args.command in {"doctor", "progress", "rejections", "handoff", "gantt", "issues", "autopilot"}:
            if args.project is None:
                status = args.command == "autopilot" and args.autopilot_command == "status"
                args.project = _infer_project(config, allow_outside=status)
        if args.command == "project":
            try:
                return _project_command(config, args)
            except OSError as exc:
                raise ConfigError(str(exc)) from exc
        if args.command == "tui":
            OrchApp(config, project=args.project).run()
            return 0
        if args.command in {"server", "serve"}:
            try:
                return _server_command(config, args)
            except (ServerError, LockError, OSError, psutil.Error, http.client.HTTPException) as exc:
                print(str(exc), file=sys.stderr)
                return 2
        if args.command == "setup-claude":
            if args.project not in config.projects:
                raise SetupError(f"Unknown project {args.project!r}; known projects: "
                                 + (", ".join(config.projects) or "(none)"))
            config_path = config.path.resolve()
            tasks_dir = (args.tasks_dir or config.project(args.project).tasks_dir).resolve()
            result = setup_claude(args.target, args.project, config_path, tasks_dir=tasks_dir,
                                  shared=args.shared, dry_run=args.dry_run)
            if args.dry_run:
                print("DRY RUN")
            print(f"Skill: {result.skill_path}")
            print(f"Settings: {result.settings_path}")
            print(f"Command: {orch_command_prefix(config_path)}")
            print(f"Tasks dir: {tasks_dir}")
            print(f"Added allow: {_json(result.added_allow)}")
            print(f"Added deny: {_json(result.added_deny)}")
            print(f"Hook added: {result.hook_added}")
            return 0
        if args.command == "setup-agy":
            if args.project not in config.projects:
                raise SetupError(f"Unknown project {args.project!r}; known projects: "
                                 + (", ".join(config.projects) or "(none)"))
            config_path = config.path.resolve()
            tasks_dir = (args.tasks_dir or config.project(args.project).tasks_dir).resolve()
            result = setup_agy(args.target, args.project, config_path, tasks_dir=tasks_dir,
                               dry_run=args.dry_run)
            if args.dry_run:
                print("DRY RUN")
            print(f"Skill: {result.skill_path}")
            print(f"Hooks: {result.hooks_path}")
            print(f"Command: {orch_command_prefix(config_path)}")
            print(f"Tasks dir: {tasks_dir}")
            print(f"Hook added: {result.hook_added}")
            return 0
        if args.command == "doctor":
            abort = threading.Event()
            # Let subprocesses and Git finish cleanup instead of interrupting worktree creation.
            previous = signal.signal(signal.SIGINT, lambda signum, frame: abort.set())
            try:
                report = run_doctor(config, args.project, profile=args.profile, build=not args.no_build,
                                    keep_worktree=args.keep_worktree, abort=abort)
            finally:
                signal.signal(signal.SIGINT, previous)
            if args.json:
                print(_json(asdict(report)))
            else:
                _doctor_table(report)
            return 1 if abort.is_set() or any(check.status == "fail" for check in report.checks) else 0
        if args.command == "plan":
            result = import_csv(config, args.project, args.file, dry_run=args.dry_run)
            if args.dry_run:
                print("DRY RUN")
            print(f"Plan: {result.plan_path}")
            print("Added: " + (", ".join(result.added) or "(none)"))
            print("Updated: " + (", ".join(result.updated) or "(none)"))
            print("Milestones added: " + (", ".join(result.milestones_added) or "(none)"))
            print(("Drafts planned: " if args.dry_run else "Drafts created: ")
                  + (", ".join(map(str, result.drafts)) or "(none)"))
            for warning in result.warnings:
                print(f"Warning: {warning}")
            return 0
        if args.command == "gantt":
            progress = collect_progress(config, args.project)
            rows = gantt_rows(progress)
            rendered = (to_csv(progress, rows, args.dialect or "generic") if args.format == "csv"
                        else to_json(progress, rows) if args.format == "json"
                        else to_mermaid(progress, rows))
            try:
                if args.o:
                    args.o.write_text(rendered, encoding="utf-8-sig" if args.format == "csv" else "utf-8",
                                      newline="")
                if args.write:
                    path = config.project(args.project).plan_path.with_suffix(".md")
                    begin, end = "<!-- orch:gantt:begin -->", "<!-- orch:gantt:end -->"
                    block = f"\n```mermaid\n{rendered}```\n"
                    original = (path.read_bytes().decode("utf-8-sig") if path.exists()
                                else f"# {args.project} plan\n")
                    first = original.find(begin)
                    last = original.find(end, first + len(begin)) if first >= 0 else -1
                    if first >= 0 and last >= 0:
                        updated = original[:first + len(begin)] + block + original[last:]
                    else:
                        updated = original + ("" if original.endswith("\n") else "\n") + "\n" + begin + block + end + "\n"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(updated, encoding="utf-8", newline="")
                    print(path)
                elif not args.o:
                    print(rendered, end="")
            except (OSError, UnicodeError) as exc:
                raise PlanError(f"gantt: {exc}") from exc
            if args.dialect == "jira":
                print("Jira importer: set date format to yyyy-MM-dd and map "
                      "Inward issue link (Blocks) to the Blocks link.", file=sys.stderr)
            for warning in progress.warnings:
                print(f"Warning: {warning}", file=sys.stderr)
            return 0
        if args.command == "quota":
            return _quota_command(config, args)
        store = (_ConsoleStore if args.command == "run" else TaskStore)(config.server.data_dir)
        if args.command in {"autopilot", "_autopilot"}:
            try:
                if args.command == "autopilot":
                    return _autopilot_command(config, store, args)
                state = autopilot.run(config, args.project, args.milestone, mode="handoff")
                return 0 if state.status == "completed" else 1
            except OSError as exc:
                raise autopilot.AutopilotError(str(exc)) from exc
        if args.command == "planner":
            return _planner_command(config, store, args)
        if args.command == "issues":
            return _issues_command(config, store, args)
        if args.command == "stats":
            return _stats_command(config, store, args)
        if args.command == "rejections":
            return _rejections_command(config, store, args)
        if args.command in {"progress", "handoff"}:
            progress = collect_progress(config, args.project)
            if args.command == "handoff":
                if args.recent < 0:
                    raise PlanError("--recent must be nonnegative")
                try:
                    briefing = render_briefing(progress, config, recent=args.recent)
                    if args.o:
                        args.o.write_text(briefing, encoding="utf-8")
                    else:
                        print(briefing, end="")
                except (OSError, UnicodeError) as exc:
                    raise PlanError(f"handoff: {exc}") from exc
            elif args.json:
                print(json.dumps(asdict(progress), ensure_ascii=False, indent=2,
                                 default=lambda value: value.isoformat() if isinstance(value, date) else str(value)))
            else:
                print("ID\tMILESTONE\tSTATE\tPLANNED\tACTUAL\tFLAGS")
                for task in progress.tasks:
                    # planned_end is exclusive internally; show the inclusive last day like gantt/csv.
                    planned = (f"{task.planned_start}/{task.planned_end - timedelta(days=1)}"
                               if task.planned_start and task.planned_end else "-")
                    actual = (f"{task.actual_start.isoformat() if task.actual_start else '-'}/"
                              f"{task.actual_end.isoformat() if task.actual_end else '-'}")
                    flags = (["ready"] if task.ready else [])
                    if task.blocked_by:
                        flags.append("blocked:" + ",".join(task.blocked_by))
                    if task.late:
                        flags.append("late")
                    print(f"{task.id}\t{task.milestone or '-'}\t{task.state}\t{planned}\t{actual}\t"
                          + (" ".join(flags) or "-"))
                for warning in progress.warnings:
                    print(f"Warning: {warning}")
                print("Next: " + (", ".join(t.id for t in progress.tasks if t.ready) or "(none)"))
            return 0

        def launch(record: TaskRecord) -> int:
            return _launch_driver(config, record)

        if args.command == "submit":
            result = ops.submit(config, store, args.task, profile=args.profile, base_branch=args.base,
                                ignore_deps=args.ignore_deps, launch=launch, by="cli")
            _submitted(result, args.json)
            return 0
        if args.command == "schedule":
            scheduled = ops.schedule_now(config, store, launch=launch)
            print(_json(asdict(scheduled)) if args.json else
                  f"{', '.join(scheduled.launched) or 'nothing to launch'} "
                  f"({scheduled.busy}/{scheduled.limit} busy)")
            return 0
        if args.command == "reopen":
            result = ops.reopen(config, store, args.id, reason=args.reason, profile=args.profile,
                                launch=launch, by="cli", run_schedule=schedule)
            _submitted(result, args.json)
            return 0
        if args.command == "abort":
            aborted = ops.abort(config, store, args.id, by="cli")
            print(f"{aborted.id}: {'abort requested' if aborted.requested else aborted.state}")
            return 0
        if args.command == "wait":
            return _wait(config, store, args.id, args.until, args.timeout, args.interval, args.json)
        if args.command == "_drive":
            try:
                handoff = store.tasks_dir / args.id / "driver.launch"
                deadline = time.monotonic() + 10
                while handoff.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                if handoff.exists():
                    raise StoreError(f"{args.id}: driver launch handoff timed out")
                record = store.load(args.id)
                # Windows venv python.exe may be a redirector: Popen returns its
                # PID, while this interpreter is its child. Transfer that ownership.
                owner = record.meta.get("pid")
                if owner and owner != os.getpid() and owner in {
                    parent.pid for parent in psutil.Process().parents()
                }:
                    record.update(pid=os.getpid(), pid_created=process_created(os.getpid()))
                record = drive_task(config, record)
            except Exception as exc:
                print(str(exc), file=sys.stderr)
                return 1
            finally:
                try:
                    schedule(config, store, launch=lambda r: _launch_driver(config, r),
                             ignore_pid=os.getpid())
                except Exception as exc:
                    print(f"Scheduling failed: {exc}", file=sys.stderr)
            return 0 if record.state == State.AWAITING_REVIEW else 1
        if args.command == "run":
            record = run_task(config, args.task, store, RunOptions(profile=args.profile))
            return 0 if record.state == State.AWAITING_REVIEW else 1
        if args.command == "status":
            if args.id is not None:
                record = store.load(args.id)
                events = record.events.tail(10)
                if args.json:
                    print(_json({"meta": record.meta, "events": events}))
                else:
                    print(_json(record.meta))
                    print("Last 10 events:")
                    for event in events:
                        print(json.dumps(event, ensure_ascii=False))
            else:
                records = store.list()
                if args.json:
                    print(_json([record.meta for record in records]))
                else:
                    from orch.web.api import quota_until

                    now = datetime.now().astimezone()
                    blocks_by_worker = {block.worker: block for block in worker_blocks(config.server.data_dir, now)}
                    print("ID\tSTATE\tPROFILE\tROUND\tUPDATED\tWAITING")
                    for record in records:
                        alive = driver_alive(record)
                        waiting = record.state in WAITING_STATES and not alive
                        dead = record.state in RUNNING_STATES and not alive
                        quota_wait = quota_until(config, record, alive, blocks_by_worker)
                        cleanup = record.state in {State.APPROVED, State.MERGED} and record.meta.get("cleanup_pending")
                        status = ("CLEANUP" if cleanup else "QUOTA" if quota_wait else "WAITING" if waiting
                                  else "DEAD" if dead else "-")
                        print("\t".join(str(record.meta[key]) for key in
                                        ("id", "state", "profile", "round", "updated")) + f"\t{status}")
            return 0
        if args.command == "approve":
            return _approve(config, store, args.id, args)
        if args.command == "merge":
            return _merge(config, store, args.id, args)
        if args.command == "clean":
            with ops._changing_queue(config):
                return _clean(config, store.load(args.id), args)
        if args.command == "review":
            return _review(config, store, args.id, args)
        record = store.load(args.id)
        if args.command == "report":
            print(ops.task_report(record), end="")
            if notes := record.events.read({"handoff"}):
                print(f"Handoff note: {notes[-1]['path']}")
        elif args.command == "pack":
            if record.state != State.AWAITING_REVIEW:
                raise packs.PackError(f"{record.id}: cannot review state {record.state.value}")
            document = packs.review_pack(config, record, _task_worktree(config, record),
                                         include_author=args.author_summary)
            print(document.text, end="")
            print(f"Answer with orch review {record.id} --pass --notes FILE [--open-issues FILE] [--carried FILE] or "
                  f"orch review {record.id} --request-changes FILE", file=sys.stderr)
        elif args.command == "diff":
            print(_task_diff(config, record, stat=args.stat), end="")
        return 0
    except KeyboardInterrupt:
        return 1
    except planner.PlannerError as exc:
        reset = exc.reset_at.isoformat() if exc.reset_at else "unknown"
        print(f"{exc} (kind={exc.kind}, reset_at={reset})", file=sys.stderr)
        return 2
    except (ConfigError, TaskSpecError, StoreError, WorktreeError, DoctorError, SetupError, upgrade.UpgradeError,
            PlanError, SchedulerError, ops.OpsError, packs.PackError, autopilot.AutopilotError,
            integration.IntegrationError, confirm.ConfirmationError, approval_request.RequestError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
