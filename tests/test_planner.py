from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

import pytest
import yaml

from orch import planner, rejections
from orch.config import PlannerConfig, load_config
from orch.proc import ProcResult, run_streaming
from orch.states import State
from orch.taskspec import parse_task
from test_pipeline import PipelineEnv, pipeline_env


@pytest.fixture
def planner_env(pipeline_env: PipelineEnv) -> PipelineEnv:
    env = pipeline_env
    script = Path(__file__).with_name("fake_claude.py").resolve()
    if os.name == "nt":
        wrapper = env.root / "fake claude.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        wrapper = env.root / "fake-claude"
        wrapper.write_text(f'#!{sys.executable}\n' + script.read_text(encoding="utf-8"), encoding="utf-8")
        wrapper.chmod(0o755)
    raw = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    raw["planner"] = {"executable": str(wrapper), "model": "sonnet", "max_turns": 4,
                      "common_args": ["--verbose"], "env": {
                          "FAKE_CLAUDE_MODE": "spec",
                          "FAKE_CLAUDE_HISTORY": str(env.root / "planner.jsonl"),
                      }}
    raw["projects"]["demo"]["planning_dir"] = str(env.root / "planning")
    env.config.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    env.config = load_config(env.config.path)
    return env


def set_mode(env: PipelineEnv, mode: str) -> None:
    env.config.planner.env["FAKE_CLAUDE_MODE"] = mode


def history(env: PipelineEnv) -> list[dict]:
    return [json.loads(line) for line in
            (env.root / "planner.jsonl").read_text(encoding="utf-8").splitlines()]


def draft(env: PipelineEnv, **kwargs: Any) -> planner.SpecDraft:
    return planner.write_spec(env.config, "demo", "T2", title="Plan title", milestone="M1",
                              depends_on=["T1"], base_branch="dev/M1", **kwargs)


def make_plan(env: PipelineEnv) -> Path:
    path = env.config.project("demo").plan_path
    path.parent.mkdir(parents=True)
    path.write_text("project: demo\nmilestones:\n- id: M1\n  title: Milestone title\n"
                    "tasks:\n- id: T2\n  milestone: M1\n  title: Plan title\n"
                    "  depends_on: [T1]\n", encoding="utf-8")
    return path


def test_args() -> None:
    assert planner.build_args(PlannerConfig(model="sonnet", common_args=["--verbose"]),
                              "session") == [
        "claude", "-p", "--output-format", "json", "--max-turns", "30",
        "--allowedTools", "Read", "Grep", "Glob", "--disallowedTools",
        "Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch",
        "--model", "sonnet", "--verbose", "--resume", "session",
    ]
    assert "--model" not in planner.build_args(PlannerConfig())


def test_result_and_answer_parsing() -> None:
    answer = {"title": 'Braces } and escaped quote "', "body": "```\n{}\n```", "more": {"a": 1}}
    bare = json.dumps(answer)
    text = f"Earlier {{unusable}}.\n```json\n{bare}\n```\nEnd"
    event = {"type": "result", "result": text, "session_id": "x", "unknown": []}
    assert planner.parse_result("\ufeff" + json.dumps(event, indent=2)) == event
    assert planner.parse_result('junk\n{"type":"result","result":"old"}\n'
                                '{"type":"assistant"}\n' + json.dumps(event) + "\n[]") == event
    assert planner.extract_answer(text) == answer
    assert planner.extract_answer(f"Here is the answer:\n{bare}\n{{}}") == answer
    with pytest.raises(ValueError, match="result object"):
        planner.parse_result('{"type":"assistant"}')
    with pytest.raises(ValueError, match="balanced"):
        planner.extract_answer("No JSON here.")


@pytest.mark.parametrize(("field", "value"), [
    ("title", 4), ("tags", [3]), ("files_hint", ["../outside"]), ("files_hint", [r"C:\other"]),
    ("files_hint", ["/absolute"]), ("files_hint", ["C:relative"]), ("acceptance", "test"), ("body", " "),
])
def test_spec_schema(field: str, value: object) -> None:
    answer = {"title": "", "tags": [], "files_hint": [], "acceptance": [], "body": "Valid body"}
    answer[field] = value
    with pytest.raises(ValueError, match=field):
        planner.validate_spec(answer)


@pytest.mark.parametrize(("verdict", "comments", "notes", "error"), [
    ("merge", "", "", "verdict"),
    ("pass", "", "", "notes"),
    ("changes_requested", " ", "", "comments"),
    ("changes_requested", "Fix it", None, "notes"),
])
def test_review_schema(verdict: str, comments: str, notes: str | None, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        planner.validate_review({"verdict": verdict, "comments": comments, "notes": notes})


@pytest.mark.parametrize("classification", [{}, {"categories": []},
                                            {"categories": ["tests", "scope"], "lesson": "Keep changes in scope."}])
def test_review_schema_accepts_optional_classification(classification: dict) -> None:
    planner.validate_review({"verdict": "changes_requested", "comments": "Fix it.", "notes": "", **classification})


@pytest.mark.parametrize(("verdict", "classification", "error"), [
    ("changes_requested", {"categories": ["unknown"]}, "unknown rejection category"),
    ("changes_requested", {"categories": "tests"}, "categories must be a list of strings"),
    ("changes_requested", {"categories": [1]}, "categories must be a list of strings"),
    ("changes_requested", {"lesson": 1}, "lesson must be a string"),
    ("pass", {"categories": ["tests"]}, "categories must be empty for pass"),
])
def test_review_schema_rejects_invalid_classification(verdict: str, classification: dict, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        planner.validate_review({"verdict": verdict, "comments": "Fix it.", "notes": "Decision.", **classification})


@pytest.mark.parametrize(("verdict", "issues"), [
    ("pass", None), ("pass", [{}]), ("pass", [{"for": "bad target", "text": "Check."}]),
    ("changes_requested", [{"text": "Fix this."}]),
])
def test_review_schema_rejects_invalid_open_issues(verdict: str, issues: object) -> None:
    with pytest.raises(ValueError, match="open_issues"):
        planner.validate_review({"verdict": verdict, "comments": "Fix it.", "notes": "Decision.",
                                 "open_issues": issues})


def test_open_issues_from_headless_review_to_draft(planner_env: PipelineEnv) -> None:
    env = planner_env
    make_plan(env)
    set_mode(env, "review-issues")
    record = env.run()
    review = planner.review_task(env.config, env.store, record.id)
    assert review.open_issues == [{"for": "T3", "text": "Check parser."}]
    planner.apply_review(env.config, env.store, record.id, review)
    event, = record.events.read({"review"})
    assert event["open_issues"] == review.open_issues
    env.store.load(record.id).transition(State.MERGED)
    set_mode(env, "spec")
    planner.write_spec(env.config, "demo", "T3", title="Parser", milestone="M1",
                       depends_on=["T2"], base_branch=None)
    prompt = history(env)[-1]["stdin"]
    assert "reviews of earlier tasks" in prompt and "From T1" in prompt and "Check parser." in prompt
    assert "The change covers the requirement." not in prompt


def test_apply_review_records_classification(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state=State.AWAITING_REVIEW.value)
    review = planner.PlannerReview("changes_requested", "Fix it.", "", planner.PlannerUsage(),
                                  categories=["tests"], lesson="Cover the edge case.")
    planner.apply_review(env.config, env.store, record.id, review)
    event, = record.events.read({"review"})
    assert event["categories"] == ["tests"] and event["lesson"] == "Cover the edge case."


def test_spec_prompt_frontmatter_and_logs(planner_env: PipelineEnv) -> None:
    env = planner_env
    make_plan(env)
    project = env.config.project("demo")
    project.standing_rules = env.root / "rules.md"
    project.standing_rules.write_text("\ufeffKeep the API stable.", encoding="utf-8")
    instructions = env.root / "instructions.md"
    instructions.write_text("Keep tasks focused.", encoding="utf-8")
    env.config.planner = replace(env.config.planner, instructions=instructions)
    project.tasks_dir.mkdir(parents=True)
    for index, example in enumerate(("oldest-example", "second-example", "latest-example")):
        path = project.tasks_dir / f"{example}.md"
        path.write_text("x" * 6000 + "past the example limit", encoding="utf-8")
        os.utime(path, (1000 + index, 1000 + index))

    pids: list[int] = []
    result = draft(env, goal="Deliver Unicode: café", on_spawn=pids.append)
    received, = history(env)
    assert pids == [received["pid"]] or (os.name == "nt" and len(pids) == 1)
    assert received["argv"] == planner.build_args(env.config.planner)[1:]
    assert received["cwd"] == str(project.repo.resolve())
    prompt = received["stdin"]
    for snippet in ("Plan title", "Milestone title", "T1", "Deliver Unicode: café", "Keep the API stable.",
                    "Keep tasks focused.", "latest-example", "second-example", '"files_hint"', "x" * 6000):
        assert snippet in prompt
    assert prompt.index("latest-example") < prompt.index("second-example")
    assert "oldest-example" not in prompt and "past the example limit" not in prompt

    path = env.root / "draft.md"
    path.write_text(result.text, encoding="utf-8")
    spec = parse_task(path)
    assert (spec.id, spec.project, spec.title) == ("T2", "demo", "Drafted task")
    assert (spec.milestone, spec.depends_on, spec.base_branch) == ("M1", ["T1"], "dev/M1")
    assert spec.tags == ["planner"] and spec.files_hint == ["answer.txt"]
    assert spec.acceptance == ["Add a test"] and spec.body.startswith("## Background")
    assert result.answer["base_branch"] == "ignored"
    assert result.usage.tokens_in == 108 and result.usage.tokens_cached_in == 11
    assert result.usage.tokens_out == 13 and result.usage.cost_usd == 0.0123

    logs = env.config.server.data_dir / "planner/demo"
    assert planner.parse_result((logs / "T2.spec.1.out.json").read_text(encoding="utf-8"))["session_id"]
    assert "fake planner stderr" in (logs / "T2.spec.1.stderr.txt").read_text(encoding="utf-8")
    assert json.loads((logs / "T2.spec.1.answer.json").read_text(encoding="utf-8")) == result.answer
    set_mode(env, "empty-title")
    assert "title: Plan title" in draft(env).text
    assert (logs / "T2.spec.2.out.json").is_file()


def test_retries_once_on_same_session(planner_env: PipelineEnv) -> None:
    set_mode(planner_env, "retry")
    result = draft(planner_env)
    first, second = history(planner_env)
    assert "--resume" not in first["argv"]
    assert second["argv"][-2:] == ["--resume", "fake-planner-session"]
    assert second["stdin"].startswith("Your reply was not valid JSON for the required schema: Expecting value")
    assert second["stdin"].endswith("Reply with only the JSON object.")
    assert result.usage.tokens_in == 216
    assert result.usage.tokens_cached_in == 22
    assert result.usage.cost_usd == pytest.approx(0.0246)
    assert result.usage.session == "fake-planner-session"


@pytest.mark.parametrize(("mode", "message", "runs"), [
    ("invalid", "Expecting value", 2), ("invalid-schema", "tags must be a list", 2),
    ("error", "Fake planner error", 1), ("nonzero", "exited with code 19", 1),
])
def test_errors(planner_env: PipelineEnv, mode: str, message: str, runs: int) -> None:
    set_mode(planner_env, mode)
    with pytest.raises(planner.PlannerError, match=message) as error:
        draft(planner_env)
    assert f"T2.spec.{runs}.out.json" in str(error.value)
    assert len(history(planner_env)) == runs


@pytest.mark.parametrize("cancel", [False, True])
def test_timeout_and_abort(planner_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch, cancel: bool) -> None:
    set_mode(planner_env, "slow")
    abort = threading.Event()

    def run_with_short_timeout(*args: Any, **kwargs: Any) -> ProcResult:
        assert kwargs["timeout_s"] == 20 * 60
        kwargs["timeout_s"] = 2
        return run_streaming(*args, **kwargs)

    monkeypatch.setattr(planner, "run_streaming", run_with_short_timeout)
    timer = threading.Timer(0.1, abort.set)
    try:
        if cancel:
            timer.start()
        start = time.monotonic()
        with pytest.raises(planner.PlannerError, match="aborted" if cancel else "timed out"):
            draft(planner_env, abort=abort)
        assert time.monotonic() - start < 15
    finally:
        timer.cancel()


@pytest.mark.parametrize("verdict", ["pass", "changes_requested"])
def test_review_prompt_event_and_apply(planner_env: PipelineEnv, verdict: str) -> None:
    env = planner_env
    set_mode(env, "review-pass" if verdict == "pass" else "review-changes")
    env.config.planner = replace(env.config.planner, max_diff_kb=1)
    record = env.run()
    worktree = Path(record.meta["worktree"])
    (worktree / "answer.txt").write_text("é" * 1000 + "diff beyond cap", encoding="utf-8")
    (worktree / "small.txt").write_bytes(b"small change\n")
    (worktree / "protected.txt").write_text("excluded validation output", encoding="utf-8")
    (worktree / "artifact.log").write_text("excluded artifact", encoding="utf-8")
    previous = record.dir / "previous.md"
    previous.write_text("\ufeffPrevious review feedback", encoding="utf-8")
    record.update(review_rounds=1, review_comments_path=str(previous),
                  validation_outputs=["protected.txt"], artifact_paths=["*.log"])
    tokens = record.meta["tokens_billable"]

    result = planner.review_task(env.config, env.store, record.id)
    assert result.verdict == verdict
    received, = history(env)
    assert received["cwd"] == str(worktree.resolve())
    prompt = received["stdin"]
    for category, help_text in rejections.CATEGORY_HELP.items():
        assert f"- {category}: {help_text}" in prompt
    delivery, = record.events.read({"pack"})
    assert prompt == (record.dir / delivery["path"]).read_text(encoding="utf-8")
    assert delivery["omitted"] == ["answer.txt"] and not delivery["author_included"]
    for marker in ("## Instructions", "## Task", "## Evidence", "## Previous comments",
                   "## Diff", "diff --git a/small.txt b/small.txt", "+small change", "Omitted patches",
                   "answer.txt", "Previous review feedback", "Review rounds used: 1 /",
                   '"verdict": "pass" | "changes_requested"'):
        assert marker in prompt
    for marker in ("diff beyond cap", "protected.txt", "artifact.log", "Billable tokens:", "diff --git a/answer.txt"):
        assert marker not in prompt
    assert env.store.load(record.id).state == State.AWAITING_REVIEW
    assert env.store.load(record.id).meta["tokens_billable"] == tokens
    event, = record.events.read({"planner"})
    assert event["job"] == "review" and event["verdict"] == verdict and event["ok"]
    assert event["tokens_in"] == 108 and event["session"] == "fake-planner-session"
    assert event["tokens_cached_in"] == 11 and event["tokens_out"] == 13
    assert event["cost_usd"] == 0.0123 and event["duration_s"] > 0

    planner.apply_review(env.config, env.store, record.id, result)
    updated = env.store.load(record.id)
    assert updated.meta["tokens_billable"] == tokens
    assert updated.events.read({"review"})[-1]["by"] == "planner"
    if verdict == "pass":
        assert updated.state == State.AWAITING_HUMAN
        assert (record.dir / "planner_notes.md").read_text(encoding="utf-8") == result.notes
    else:
        assert updated.state == State.CHANGES_REQUESTED
        assert Path(updated.meta["review_comments_path"]).read_text(encoding="utf-8") == result.comments


def test_review_pack_error_logs_failure(planner_env: PipelineEnv) -> None:
    env = planner_env
    record = env.run()
    rules = env.root / "large.md"
    rules.write_text("x" * (201 * 1024), encoding="utf-8")
    env.config.project("demo").standing_rules = rules
    with pytest.raises(planner.PlannerError, match="rules="):
        planner.review_task(env.config, env.store, record.id)
    event, = record.events.read({"planner"})
    assert not event["ok"] and "rules=" in event["error"]
    assert event["tokens_in"] == 0 and event["verdict"] is None
    assert not record.events.read({"pack"})
    assert not (env.root / "planner.jsonl").exists()
    assert env.store.load(record.id).state == State.AWAITING_REVIEW


def test_review_failure_event(planner_env: PipelineEnv) -> None:
    env = planner_env
    record = env.run()
    set_mode(env, "invalid-schema")
    with pytest.raises(planner.PlannerError, match="verdict"):
        planner.review_task(env.config, env.store, record.id)
    event, = record.events.read({"planner"})
    assert not event["ok"] and "verdict" in event["error"]
    assert event["tokens_in"] == 216 and event["verdict"] is None
    assert env.store.load(record.id).meta == record.meta
