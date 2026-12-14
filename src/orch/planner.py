"""Run a headless planner through a validated JSON contract."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path, PureWindowsPath
import re
import threading

import yaml

from orch import ops, rejections
from orch.config import Config, ConfigError, PLANNER_DISALLOWED_TOOLS, PlannerConfig, Project
from orch.pipeline import build_report
from orch.plan.model import PlanError, load_plan
from orch.proc import ProcError, run_streaming
from orch.states import State
from orch.store import StoreError, TaskRecord, TaskStore
from orch.taskspec import TaskSpecError, parse_task_text
from orch.workers import merge_env
from orch.worktree import WorktreeError, diff, open_worktree


@dataclass(frozen=True)
class PlannerUsage:
    tokens_in: int = 0
    tokens_cached_in: int = 0
    tokens_out: int = 0
    cost_usd: float | None = None
    duration_s: float = 0.0
    session: str | None = None

    def plus(self, other: "PlannerUsage") -> "PlannerUsage":
        cost = (None if self.cost_usd is None and other.cost_usd is None
                else (self.cost_usd or 0.0) + (other.cost_usd or 0.0))
        return PlannerUsage(self.tokens_in + other.tokens_in,
                            self.tokens_cached_in + other.tokens_cached_in,
                            self.tokens_out + other.tokens_out, cost,
                            self.duration_s + other.duration_s, other.session or self.session)


class PlannerError(Exception):
    """A planner job could not produce a usable result."""

    def __init__(self, message: str, usage: PlannerUsage = PlannerUsage()) -> None:
        super().__init__(message)
        self.usage = usage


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


def validate_review(answer: dict) -> None:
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
    rejections.normalize_categories(categories)
    if verdict == "pass" and categories:
        raise ValueError("categories must be empty for pass")
    if "lesson" in answer:
        rejections.normalize_lesson(_string(answer, "lesson"))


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


def _run(config: Config, project: str, task_id: str, job: str, prompt: str, cwd: Path,
         validate: Callable[[dict], None], *, abort: threading.Event | None,
         on_spawn: Callable[[int], None] | None) -> tuple[dict, PlannerUsage]:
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
            with log:
                process = run_streaming(
                    build_args(config.planner, resume), cwd=cwd, stdin_text=prompt,
                    timeout_s=config.planner.timeout_min * 60, on_stdout_line=log.write,
                    stderr_path=directory / f"{stem}.stderr.txt", abort=abort,
                    on_spawn=on_spawn, env=merge_env(config.planner.env),
                )
            output_error = None
            try:
                result = parse_result(out.read_text(encoding="utf-8"))
            except ValueError as exc:
                result = {}
                output_error = str(exc)
            attempt_usage = _usage(result, process.duration_s)
            usage = usage.plus(attempt_usage)
            if process.aborted:
                raise PlannerError(f"{out}: planner aborted", usage)
            if process.timed_out:
                raise PlannerError(f"{out}: planner timed out", usage)
            if process.exit_code != 0:
                raise PlannerError(f"{out}: planner exited with code {process.exit_code}", usage)
            if result.get("is_error") is True:
                detail = result.get("result") or result.get("subtype") or "unknown error"
                raise PlannerError(f"{out}: Claude Code reported an error: {detail}", usage)
            try:
                if output_error is not None:
                    raise ValueError(output_error)
                answer = extract_answer(_string(result, "result"))
                validate(answer)
            except (ValueError, RecursionError) as exc:
                if attempt or not attempt_usage.session:
                    raise PlannerError(f"{out}: {exc}", usage) from exc
                resume = attempt_usage.session
                prompt = (f"Your reply was not valid JSON for the required schema: {exc}. "
                          "Reply with only the JSON object.")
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
        "and acceptance criteria precise enough that the coding agent needs no follow-up."
    )
    return "\n\n".join(sections)


def write_spec(config: Config, project: str, task_id: str, *, title: str, milestone: str | None,
               depends_on: list[str], base_branch: str | None, goal: str | None = None,
               cwd: Path | None = None, abort: threading.Event | None = None,
               on_spawn: Callable[[int], None] | None = None) -> SpecDraft:
    usage = PlannerUsage()
    try:
        destination = spec_path(config, project, task_id)
        settings = _project(config, project)
        prompt = build_spec_prompt(config, settings, task_id, title=title, milestone=milestone,
                                   depends_on=depends_on, goal=goal)
        answer, usage = _run(config, project, task_id, "spec", prompt, cwd or settings.repo,
                             validate_spec, abort=abort, on_spawn=on_spawn)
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


def build_review_prompt(config: Config, record: TaskRecord, task: str, report: str,
                        changes: str, previous_comments: str) -> str:
    limit = config.planner.max_diff_kb * 1024
    diff_bytes = changes.encode("utf-8")
    if len(diff_bytes) > limit:
        changes = diff_bytes[:limit].decode("utf-8", errors="ignore") + "\n[diff truncated]"
    sections = [
        f"You review one task's change for project {record.meta['project']}; you may only read "
        "files. The orchestrator already ran the build and tests (results below). "
        "Judge whether the change is correct and complete against the task description.",
        f"Task description:\n{task}",
        f"Report:\n{report}",
        f"Diff:\n{changes}",
        f"Previous review comments:\n{previous_comments}",
        f"Review rounds used: {record.meta.get('review_rounds', 0)} / {config.limits.max_review_rounds}",
    ]
    if config.planner.instructions is not None:
        rules = config.planner.instructions.read_text(encoding="utf-8-sig")
        sections.append(f"Planner instructions:\n{rules}")
    sections.append(
        'Reply with only this JSON object: {"verdict": "pass" | "changes_requested", '
        '"comments": str, "notes": str, "categories": [str], "lesson": str}. '
        "For changes_requested, comments must be non-empty "
        "and include all requested changes at once. For pass, notes must be non-empty and "
        "include decisions and reasons, dropped alternatives, and open issues. "
        "Categories must be non-empty for changes_requested and empty for pass. "
        "For changes_requested, lesson is an optional single-sentence rule (at most 300 characters), "
        "general enough to prevent the same kind of rejection in future tasks of this project, or \"\". "
        "Use an empty lesson for pass."
    )
    sections.append(
        "Rejection categories:\n"
        + "\n".join(f"- {category}: {rejections.CATEGORY_HELP[category]}" for category in rejections.CATEGORIES)
    )
    return "\n\n".join(sections)


def review_task(config: Config, store: TaskStore, task_id: str, *,
                abort: threading.Event | None = None,
                on_spawn: Callable[[int], None] | None = None) -> PlannerReview:
    try:
        _check_task_id(task_id)
        record = store.load(task_id)
    except StoreError as exc:
        raise PlannerError(str(exc)) from exc

    def log(ok: bool, usage: PlannerUsage, verdict: str | None = None, **fields: str) -> None:
        try:
            record.events.append("planner", round=record.round, job="review", verdict=verdict,
                                 ok=ok, **asdict(usage), **fields)
        except OSError as exc:
            raise PlannerError(f"{record.events.path}: {exc}", usage) from exc

    try:
        if record.state != State.AWAITING_REVIEW:
            raise PlannerError(f"{task_id}: cannot review state {record.state.value}")
        project = _project(config, record.meta["project"])
        if not record.meta.get("worktree") or not record.meta.get("base_commit"):
            raise PlannerError(f"{task_id}: no worktree/base_commit recorded")
        wt = open_worktree(project.repo, Path(record.meta["worktree"]),
                           record.meta["branch"], record.meta["base_commit"])
        task = (record.dir / "task.md").read_text(encoding="utf-8-sig")
        report = build_report(record, wt)
        changes = diff(wt, exclude=set(record.meta.get("validation_outputs", [])),
                       artifact_paths=record.meta.get("artifact_paths", project.artifact_paths))
        previous = record.meta.get("review_comments_path")
        previous_comments = ""
        if previous:
            try:
                previous_comments = Path(previous).read_text(encoding="utf-8-sig")
            except FileNotFoundError:
                pass
        prompt = build_review_prompt(config, record, task, report, changes, previous_comments)
        answer, usage = _run(config, project.name, task_id, "review", prompt, wt.path,
                             validate_review, abort=abort, on_spawn=on_spawn)
    except PlannerError as exc:
        log(False, exc.usage, error=str(exc))
        raise
    except (ConfigError, OSError, UnicodeError, WorktreeError) as exc:
        log(False, PlannerUsage(), error=str(exc))
        raise PlannerError(f"{task_id}: {exc}") from exc

    log(True, usage, answer["verdict"])
    return PlannerReview(answer["verdict"], answer["comments"], answer["notes"], usage,
                         categories=answer.get("categories", []), lesson=answer.get("lesson", ""))


def apply_review(config: Config, store: TaskStore, task_id: str, review: PlannerReview, *,
                 by: str = "planner", launch: ops.Launch | None = None) -> TaskRecord | ops.Submitted:
    try:
        validate_review(asdict(review))
    except ValueError as exc:
        raise PlannerError(f"{task_id}: {exc}", review.usage) from exc
    notes = review.notes if review.notes.strip() else None
    return ops.review(config, store, task_id, verdict=review.verdict,
                      comments=review.comments, notes=notes, by=by, launch=launch,
                      categories=review.categories or None, lesson=review.lesson or None)
