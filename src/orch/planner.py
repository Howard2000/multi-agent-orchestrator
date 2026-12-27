"""Run a headless planner through a validated JSON contract."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
import json
import math
from pathlib import Path, PureWindowsPath
import re
import threading
from typing import Literal

import yaml

from orch import open_issues, ops, rejections
from orch.config import Config, ConfigError, PLANNER_DISALLOWED_TOOLS, PlannerConfig, Profile, Project
from orch.packs import PackError, review_pack
from orch.plan.model import PlanError, load_plan
from orch.proc import ProcError, run_streaming
from orch.quota import FailureKind, block_worker, claude_failure
from orch.states import State
from orch.store import StoreError, TaskRecord, TaskStore
from orch.taskspec import TaskSpecError, parse_task_text
from orch.workers import Worker, WorkerTurn, check_worker_quota, get_worker, merge_env
from orch.workers.claude_code import ClaudeCodeWorker, result_errors
from orch.worktree import Worktree, WorktreeError, audit, open_worktree, snapshot


@dataclass(frozen=True)
class PlannerUsage:
    tokens_in: int = 0
    tokens_cached_in: int = 0
    tokens_out: int = 0
    cost_usd: float | None = None
    duration_s: float = 0.0
    session: str | None = None
    # When only some attempts have prices, the total stays unknown.
    partial_cost_usd: float | None = None

    def plus(self, other: "PlannerUsage") -> "PlannerUsage":
        cost: float | None = None
        partial: float | None = None
        if self.cost_usd is not None and other.cost_usd is not None:
            cost = self.cost_usd + other.cost_usd
        else:
            known = [v for v in (self.cost_usd, other.cost_usd, self.partial_cost_usd, other.partial_cost_usd)
                     if v is not None]
            if known:
                partial = sum(known)
        return PlannerUsage(self.tokens_in + other.tokens_in,
                            self.tokens_cached_in + other.tokens_cached_in,
                            self.tokens_out + other.tokens_out, cost,
                            self.duration_s + other.duration_s, other.session or self.session, partial)


RetryAllowed = Callable[[PlannerUsage], bool]


class PlannerError(Exception):
    """A planner job could not produce a usable result."""

    def __init__(self, message: str, usage: PlannerUsage = PlannerUsage(), *,
                 kind: FailureKind | Literal["budget"] = "other", reset_at: datetime | None = None) -> None:
        self.kind = kind
        self.reset_at = reset_at
        super().__init__(message)
        self.usage = usage


class ReviewerQuotaError(PlannerError):
    """A reviewer must wait for its quota to reset."""

    def __init__(self, message: str, usage: PlannerUsage = PlannerUsage(), *,
                 reset_at: datetime | None = None) -> None:
        if reset_at is not None:
            message += f" (resets at {reset_at.isoformat()})"
        super().__init__(message, usage, kind="quota", reset_at=reset_at)


@dataclass(frozen=True)
class SpecDraft:
    text: str
    answer: dict
    usage: PlannerUsage


@dataclass(frozen=True)
class PlannerReview:
    verdict: str
    comments: str
    notes: str
    usage: PlannerUsage
    categories: list[str] = field(default_factory=list)
    lesson: str = ""
    open_issues: list[dict[str, str | None]] = field(default_factory=list)
    carried: list[dict[str, str]] = field(default_factory=list)


def build_args(config: PlannerConfig, resume_session: str | None = None) -> list[str]:
    args = [config.executable, "-p", "--output-format", "json", "--max-turns",
            str(config.max_turns), "--allowedTools", *config.allowed_tools,
            "--disallowedTools", *PLANNER_DISALLOWED_TOOLS]
    if config.model is not None:
        args.extend(["--model", config.model])
    args.extend(config.common_args)
    if resume_session is not None:
        args.extend(["--resume", resume_session])
    return args


def parse_result(stdout: str) -> dict:
    """Accept one JSON result or the last result in a stream of JSON lines."""
    def result(text: str) -> dict | None:
        try:
            value = json.loads(text.lstrip("\ufeff"))
        except (ValueError, RecursionError):
            return None
        return value if isinstance(value, dict) and value.get("type") == "result" else None

    if value := result(stdout):
        return value
    for line in reversed(stdout.split("\n")):
        if value := result(line):
            return value
    raise ValueError("Claude Code output has no result object")


def extract_answer(text: str) -> dict:
    if fence := re.search(r"```json[^\S\n]*\n(.*?)^[ \t]*```[^\S\n]*$", text,
                          re.IGNORECASE | re.DOTALL | re.MULTILINE):
        candidate = fence[1]
    else:
        start = text.find("{")
        depth = 0
        quoted = escaped = False
        candidate = ""
        if start >= 0:
            for index in range(start, len(text)):
                char = text[index]
                if quoted:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == '"':
                        quoted = False
                elif char == '"':
                    quoted = True
                elif char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    if depth == 0:
                        candidate = text[start:index + 1]
                        break
        if not candidate:
            raise ValueError("result contains no balanced JSON object")
    answer = json.loads(candidate)
    if not isinstance(answer, dict):
        raise ValueError("answer must be a JSON object")
    return answer


def _string(answer: dict, key: str) -> str:
    value = answer.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    value.encode("utf-8")
    return value


def validate_spec(answer: dict) -> None:
    _string(answer, "title")
    for key in ("tags", "files_hint", "acceptance"):
        values = answer.get(key)
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ValueError(f"{key} must be a list of strings")
        for value in values:
            value.encode("utf-8")
    for value in answer["files_hint"]:
        path = PureWindowsPath(value)
        if (not path.parts or path.anchor or ".." in path.parts or ":" in value
                or any(ord(char) < 32 for char in value)):
            raise ValueError(f"files_hint path must be repository-relative: {value!r}")
    if not _string(answer, "body").strip():
        raise ValueError("body must be non-empty markdown")


def validate_review(answer: dict, received: list[open_issues.CarriedIssue] | None = None) -> None:
    """Validate the verdict and normalize headless review metadata in place for logging and application."""
    verdict = _string(answer, "verdict")
    if verdict not in ("pass", "changes_requested"):
        raise ValueError("verdict must be pass or changes_requested")
    comments = _string(answer, "comments")
    notes = _string(answer, "notes")
    if verdict == "changes_requested" and not comments.strip():
        raise ValueError("comments must be non-empty for changes_requested")
    if verdict == "pass" and not notes.strip():
        raise ValueError("notes must be non-empty for pass")
    categories = answer.get("categories", [])
    if not isinstance(categories, list) or not all(isinstance(category, str) for category in categories):
        raise ValueError("categories must be a list of strings")
    warnings: list[str] = []
    if verdict == "pass" and categories:
        raise ValueError("categories must be empty for pass")
    if verdict == "changes_requested":
        categories = rejections.normalize_categories(categories, warnings=warnings)
    lesson = _string(answer, "lesson") if "lesson" in answer else ""
    lesson = rejections.normalize_lesson(lesson, warnings=warnings) or ""
    issues = open_issues.normalize(answer.get("open_issues", []), warnings=warnings)
    if issues and verdict != "pass":
        raise ValueError("open_issues must be empty for changes_requested")
    if lesson and verdict == "pass":
        warnings.append("Dropped lesson for pass")
        lesson = ""
    carried = open_issues.answers(answer.get("carried", []), verdict, received_issues=received, warnings=warnings)
    answer.update(categories=categories, lesson=lesson, open_issues=issues, carried=carried, warnings=warnings)


def _usage(result: dict, duration: float) -> PlannerUsage:
    usage = result.get("usage")
    usage = usage if isinstance(usage, dict) else {}

    def count(key: str) -> int:
        value = usage.get(key)
        return value if type(value) is int and value >= 0 else 0

    cost = result.get("total_cost_usd")
    try:
        usd = float(cost) if isinstance(cost, (float, int)) and not isinstance(cost, bool) and cost >= 0 and math.isfinite(cost) else None
    except OverflowError:
        usd = None
    session = result.get("session_id")
    return PlannerUsage(count("input_tokens") + count("cache_creation_input_tokens"),
                        count("cache_read_input_tokens"), count("output_tokens"), usd,
                        duration, session if isinstance(session, str) and session.strip() else None)


def _validated_answer(text: str, validate: Callable[[dict], None]) -> dict:
    answer = extract_answer(text)
    validate(answer)
    return answer


def _retry_prompt(exc: Exception, attempt: int, out: Path, usage: PlannerUsage,
                  can_retry: RetryAllowed | None) -> str:
    if attempt or not usage.session:
        raise PlannerError(f"{out}: {exc}", usage) from exc
    if can_retry is not None and not can_retry(usage):
        raise PlannerError(f"{out}: retry would exceed budget", usage, kind="budget") from exc
    return (f"Your reply was not valid JSON for the required schema: {exc}. "
            "Reply with only the JSON object.")


def _run(config: Config, project: str, task_id: str, job: str, prompt: str, cwd: Path,
         validate: Callable[[dict], None], *, abort: threading.Event | None,
         on_spawn: Callable[[int], None] | None, can_retry: RetryAllowed | None = None) -> tuple[dict, PlannerUsage]:
    directory = config.server.data_dir / "planner" / project
    usage = PlannerUsage()
    resume = None
    n = 0
    out = directory
    try:
        directory.mkdir(parents=True, exist_ok=True)
        for attempt in range(2):
            while True:
                n += 1
                stem = f"{task_id}.{job}.{n}"
                out = directory / f"{stem}.out.json"
                try:
                    log = out.open("x", encoding="utf-8", newline="")
                    break
                except FileExistsError:
                    continue
            stderr = directory / f"{stem}.stderr.txt"
            previous = usage
            if attempt:
                # A failed second process or unreadable output has no known price.
                usage = previous.plus(PlannerUsage())
            with log:
                process = run_streaming(
                    build_args(config.planner, resume), cwd=cwd, stdin_text=prompt,
                    timeout_s=config.planner.timeout_min * 60, on_stdout_line=log.write,
                    stderr_path=stderr, abort=abort,
                    on_spawn=on_spawn, env=merge_env(config.planner.env),
                )
            output_error = None
            try:
                result = parse_result(out.read_text(encoding="utf-8"))
            except ValueError as exc:
                result = {}
                output_error = str(exc)
            attempt_usage = _usage(result, process.duration_s)
            usage = previous.plus(attempt_usage) if attempt else attempt_usage
            if process.aborted:
                raise PlannerError(f"{out}: planner aborted", usage)
            if process.timed_out:
                raise PlannerError(f"{out}: planner timed out", usage)
            errors = result_errors(result)
            if process.exit_code != 0 or errors or output_error:
                kind, reset, detail = claude_failure(
                    errors, stderr, quota_patterns=config.planner.quota_patterns,
                    unavailable_patterns=config.planner.unavailable_patterns,
                )
                problem = (f"planner exited with code {process.exit_code}" if process.exit_code != 0
                           else output_error or "Claude Code reported an error")
                if detail:
                    problem += f": {detail}"
                raise PlannerError(f"{out}: {problem}", usage, kind=kind, reset_at=reset)
            try:
                answer = _validated_answer(_string(result, "result"), validate)
            except (ValueError, RecursionError) as exc:
                prompt = _retry_prompt(exc, attempt, out, usage, can_retry)
                resume = usage.session
                continue
            (directory / f"{stem}.answer.json").write_text(
                json.dumps(answer, indent=2) + "\n", encoding="utf-8",
            )
            return answer, usage
    except (OSError, UnicodeError, ProcError) as exc:
        raise PlannerError(f"{out}: {exc}", usage) from exc
    raise AssertionError("planner attempts exhausted")


def _check_task_id(task_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", task_id):
        raise PlannerError(f"Invalid task id: {task_id!r}")


def _project(config: Config, name: str) -> Project:
    path = PureWindowsPath(name)
    if path.parts != (name,) or path.anchor or name == ".." or ":" in name:
        raise PlannerError(f"Invalid planner project name: {name!r}")
    return config.project(name)


def spec_path(config: Config, project: str, task_id: str) -> Path:
    _check_task_id(task_id)
    return _project(config, project).tasks_dir / f"{task_id}.md"


def build_spec_prompt(config: Config, project: Project, task_id: str, *, title: str,
                      milestone: str | None, depends_on: list[str], goal: str | None) -> str:
    plan = load_plan(project.plan_path)
    milestone_title = next((entry.title for entry in plan.milestones if entry.id == milestone), None)
    task = {"id": task_id, "title": title, "milestone": milestone,
            "milestone_title": milestone_title, "depends_on": depends_on}
    sections = [
        f"You are the planner for project {project.name}. You write one task description for a "
        "coding agent (Codex) that edits code in an isolated worktree; an orchestrator builds and "
        "tests outside its sandbox. You may only read the repository (Read, Grep, Glob). "
        "Do not ask questions; decide.",
        "Plan task:\n" + json.dumps(task, ensure_ascii=False, indent=2),
    ]
    if goal is not None:
        sections.append(f"Goal:\n{goal}")
    issues = open_issues.carried(TaskStore(config.server.data_dir), project.name, task_id, depends_on)
    if issues:
        sections.append(open_issues.render(issues, limit=None))
    for label, path in (("Standing rules", project.standing_rules),
                        ("Planner instructions", config.planner.instructions)):
        if path is not None:
            sections.append(f"{label}:\n{path.read_text(encoding='utf-8-sig')}")
    examples = sorted((path for path in project.tasks_dir.glob("*.md") if path.is_file()),
                      key=lambda path: (-path.stat().st_mtime_ns, path.name))
    for path in examples[:2]:
        with path.open(encoding="utf-8-sig") as stream:
            sections.append(f"Style example ({path.name}):\n{stream.read(6000)}")
    sections.append(
        'Reply with only this JSON object: {"title": str, "tags": [str], "files_hint": [str], '
        '"acceptance": [str], "body": str}. Use repository-relative paths in files_hint. '
        "Write the body in markdown with background, what to change, what not to change, "
        "and acceptance criteria precise enough that the coding agent needs no follow-up. "
        "Do not ask the coding agent to run the full test suite or the project's checks. "
        "The orchestrator runs all checks after every round. You may name individual test files "
        "that cover the change."
    )
    return "\n\n".join(sections)


def write_spec(config: Config, project: str, task_id: str, *, title: str, milestone: str | None,
               depends_on: list[str], base_branch: str | None, goal: str | None = None,
               cwd: Path | None = None, abort: threading.Event | None = None,
               on_spawn: Callable[[int], None] | None = None,
               can_retry: RetryAllowed | None = None) -> SpecDraft:
    usage = PlannerUsage()
    try:
        destination = spec_path(config, project, task_id)
        settings = _project(config, project)
        prompt = build_spec_prompt(config, settings, task_id, title=title, milestone=milestone,
                                   depends_on=depends_on, goal=goal)
        answer, usage = _run(config, project, task_id, "spec", prompt, cwd or settings.repo,
                             validate_spec, abort=abort, on_spawn=on_spawn, can_retry=can_retry)
        frontmatter = {"id": task_id, "project": project,
                       "title": answer["title"] if answer["title"].strip() else title,
                       **{key: answer[key] for key in ("tags", "files_hint", "acceptance")}}
        if milestone is not None:
            frontmatter["milestone"] = milestone
        if depends_on:
            frontmatter["depends_on"] = depends_on
        if base_branch is not None:
            frontmatter["base_branch"] = base_branch
        header = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False)
        text = f"---\n{header}---\n\n{answer['body'].strip()}\n"
        parse_task_text(text, destination)
        return SpecDraft(text, answer, usage)
    except (ConfigError, OSError, UnicodeError, PlanError, TaskSpecError, yaml.YAMLError) as exc:
        raise PlannerError(f"{task_id}: {exc}", usage) from exc


def _review_directory(record: TaskRecord) -> Path:
    root = record.dir / "review-runs"
    root.mkdir(exist_ok=True)
    n = 1
    while True:
        directory = root / f"r{record.round}.{n}"
        try:
            directory.mkdir()
            return directory
        except FileExistsError:
            n += 1


def _turn_error(turn: WorkerTurn, usage: PlannerUsage) -> PlannerError:
    detail = turn.errors[-1] if turn.errors else ""
    if turn.aborted or turn.timed_out:
        message = "reviewer aborted" if turn.aborted else "reviewer timed out"
        return PlannerError(f"{message}: {detail}" if detail else message, usage)
    if turn.quota:
        return ReviewerQuotaError(turn.quota_message or detail or "Reviewer quota exhausted",
                                  usage, reset_at=turn.quota_reset_at)
    message = (turn.sandbox_error or turn.unavailable_message or detail
               or f"reviewer exited with code {turn.exit_code}")
    return PlannerError(message, usage, kind="unavailable" if turn.unavailable else "other")


def _worker_review(config: Config, store: TaskStore, record: TaskRecord, wt: Worktree,
                   worker: Worker, profile: Profile, prompt: str, validate: Callable[[dict], None], *, timeout_s: int,
                   abort: threading.Event | None,
                   on_spawn: Callable[[int], None] | None,
                   can_retry: RetryAllowed | None = None) -> tuple[dict, PlannerUsage]:
    if isinstance(worker, ClaudeCodeWorker):
        worker.planner = config.planner
    out = _review_directory(record)
    before = snapshot(wt)
    usage = PlannerUsage()
    try:
        margin = timedelta(seconds=config.limits.quota_margin_s)
        for attempt in range(2):
            block = check_worker_quota(config, worker, record.id, datetime.now, abort)
            if abort is not None and abort.is_set():
                raise PlannerError("reviewer aborted", usage)
            if block:
                # planner_call adds the margin once. A pre-turn check costs nothing.
                raise ReviewerQuotaError(block.message, usage if attempt else PlannerUsage(cost_usd=0),
                                         reset_at=block.until - margin)
            try:
                turn = worker.run_turn(
                    profile, prompt, cwd=wt.path, sandbox="read-only", out_dir=out,
                    round=attempt + 1, resume_session=usage.session, timeout_s=timeout_s,
                    abort=abort, on_spawn=on_spawn,
                )
            except Exception as exc:
                if attempt:
                    usage = usage.plus(PlannerUsage())
                raise PlannerError(f"{out}: {exc}", usage) from exc
            attempt_usage = PlannerUsage(
                max(0, turn.tokens_in - turn.tokens_cached_in), turn.tokens_cached_in,
                turn.tokens_out, turn.cost_usd, turn.duration_s, turn.session_id,
            )
            usage = usage.plus(attempt_usage) if attempt else attempt_usage
            if not turn.ok:
                if turn.quota_window_full and turn.quota_reset_at and turn.quota_message:
                    block_worker(config.server.data_dir, worker.name, turn.quota_reset_at + margin,
                                 turn.quota_message, record.id)
                raise _turn_error(turn, usage)
            try:
                return _validated_answer(turn.final_message, validate), usage
            except (ValueError, RecursionError) as exc:
                prompt = _retry_prompt(exc, attempt, out, usage, can_retry)
        raise AssertionError("review attempts exhausted")
    finally:
        # A timeout or adapter error cannot make stale validation safe to reuse.
        try:
            after = snapshot(wt)
        except (WorktreeError, OSError) as exc:
            raise PlannerError(f"{record.id}: {exc}", usage) from exc
        if after != before:
            changes = audit(before, after, forbidden_paths=[], max_changed_files=len(after.files))
            paths = (["HEAD"] if changes.head_moved else []) + changes.round_changed
            message = f"{record.id}: reviewer_changed_worktree: {', '.join(paths)}"
            try:
                ops.fail_review(config, store, record.id, paths)
            except Exception as exc:
                # Any failure here, including LockError, must retain the invalidation evidence.
                raise PlannerError(f"{message} (could not record failure: {exc})", usage) from exc
            raise PlannerError(message, usage)


def review_task(config: Config, store: TaskStore, task_id: str, *,
                abort: threading.Event | None = None,
                on_spawn: Callable[[int], None] | None = None,
                can_retry: RetryAllowed | None = None) -> PlannerReview:
    try:
        _check_task_id(task_id)
        record = store.load(task_id)
    except StoreError as exc:
        raise PlannerError(str(exc)) from exc

    reviewer_fields: dict[str, object] = {}

    def log(ok: bool, usage: PlannerUsage, verdict: str | None = None, **fields: str) -> None:
        usage_fields = asdict(usage)
        if usage.partial_cost_usd is None:
            del usage_fields["partial_cost_usd"]
        try:
            record.events.append("planner", round=record.round, job="review", verdict=verdict,
                                 ok=ok, **usage_fields, **reviewer_fields, **fields)
        except OSError as exc:
            detail = f"{record.events.path}: {exc}"
            if "error" in fields:
                detail = f"{fields['error']} (could not log planner event: {detail})"
            raise PlannerError(detail, usage) from exc

    try:
        if record.state != State.AWAITING_REVIEW:
            raise PlannerError(f"{task_id}: cannot review state {record.state.value}")
        role = config.roles.reviewer
        if role is not None:
            profile = config.profile(role.profile)
            worker = get_worker(config, profile)
            turns = record.events.read({"agent_turn"})
            last = turns[-1] if turns else {}
            reviewer_fields = dict(worker=worker.name, profile=profile.name, model=profile.model_label,
                                   same_model=(profile.model is not None and last.get("model") not in (None, "default")
                                               and worker.name == last.get("worker")
                                               and profile.model == last.get("model")))
            if not worker.supports_read_only():
                raise PlannerError(f"roles.reviewer.profile {profile.name!r}: "
                                   f"worker {worker.name!r} does not support read-only review")
        project = _project(config, record.meta["project"])
        if not record.meta.get("worktree") or not record.meta.get("base_commit"):
            raise PlannerError(f"{task_id}: no worktree/base_commit recorded")
        wt = open_worktree(project.repo, Path(record.meta["worktree"]),
                           record.meta["branch"], record.meta["base_commit"])
        pack = review_pack(config, record, wt)

        def validate(answer: dict) -> None:
            validate_review(answer, pack.carried)

        if role is None:
            answer, usage = _run(config, project.name, task_id, "review", pack.text, wt.path,
                                 validate, abort=abort, on_spawn=on_spawn, can_retry=can_retry)
        else:
            answer, usage = _worker_review(config, store, record, wt, worker, profile, pack.text, validate,
                                           timeout_s=role.timeout_min * 60, abort=abort, on_spawn=on_spawn,
                                           can_retry=can_retry)
    except PlannerError as exc:
        log(False, exc.usage, error=str(exc))
        raise
    except (ConfigError, OSError, PackError, UnicodeError, WorktreeError) as exc:
        log(False, PlannerUsage(), error=str(exc))
        raise PlannerError(f"{task_id}: {exc}") from exc

    if answer["warnings"]:
        reviewer_fields["warnings"] = answer["warnings"]
    log(True, usage, answer["verdict"])
    return PlannerReview(answer["verdict"], answer["comments"], answer["notes"], usage,
                         categories=answer["categories"], lesson=answer["lesson"],
                         open_issues=answer["open_issues"], carried=answer["carried"])


def apply_review(config: Config, store: TaskStore, task_id: str, review: PlannerReview, *,
                 by: str = "planner", launch: ops.Launch | None = None) -> TaskRecord | ops.Submitted:
    try:
        answer = asdict(review)
        validate_review(answer)
    except ValueError as exc:
        raise PlannerError(f"{task_id}: {exc}", review.usage) from exc
    notes = review.notes if review.notes.strip() else None
    return ops.review(config, store, task_id, verdict=review.verdict,
                      comments=review.comments, notes=notes, by=by, launch=launch,
                      categories=answer["categories"] or None, lesson=answer["lesson"] or None,
                      open_issues=answer["open_issues"], carried=answer["carried"] or None,
                      carried_warnings=answer["warnings"],
                      max_review_rounds=config.limits.max_review_rounds)
