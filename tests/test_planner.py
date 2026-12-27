from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from orch import ops, pipeline, planner, rejections, scheduler
from orch.config import (
    AntigravityConfig, CheckSpec, ClaudeCodeConfig, PlannerConfig, Profile, ReviewerConfig, load_config,
)
from orch.open_issues import CarriedIssue
from orch.proc import ProcResult, run_streaming
from orch.quota import claude_failure, worker_block
from orch.states import State
from orch.taskspec import parse_task
from orch.workers import codex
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
    (None, "", "Decision.", "verdict"),
    ("pass", None, "Decision.", "comments"),
    ("pass", "", "", "notes"),
    ("changes_requested", " ", "", "comments"),
    ("changes_requested", "Fix it", None, "notes"),
])
def test_review_schema(verdict: str | None, comments: str | None, notes: str | None, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        planner.validate_review({"verdict": verdict, "comments": comments, "notes": notes})


@pytest.mark.parametrize("classification", [{}, {"categories": []},
                                            {"categories": ["tests", "scope"], "lesson": "Keep changes in scope."}])
def test_review_schema_accepts_optional_classification(classification: dict) -> None:
    planner.validate_review({"verdict": "changes_requested", "comments": "Fix it.", "notes": "", **classification})


@pytest.mark.parametrize(("verdict", "classification", "error"), [
    ("changes_requested", {"categories": "tests"}, "categories must be a list of strings"),
    ("changes_requested", {"categories": [1]}, "categories must be a list of strings"),
    ("changes_requested", {"lesson": 1}, "lesson must be a string"),
    ("pass", {"categories": ["tests"]}, "categories must be empty for pass"),
])
def test_review_schema_rejects_invalid_classification(verdict: str, classification: dict, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        planner.validate_review({"verdict": verdict, "comments": "Fix it.", "notes": "Decision.", **classification})


@pytest.mark.parametrize(("verdict", "issues"), [
    ("pass", None),
    ("changes_requested", [{"text": "Fix this."}]),
])
def test_review_schema_rejects_invalid_open_issues(verdict: str, issues: object) -> None:
    with pytest.raises(ValueError, match="open_issues"):
        planner.validate_review({"verdict": verdict, "comments": "Fix it.", "notes": "Decision.",
                                 "open_issues": issues})


@pytest.mark.parametrize(("verdict", "metadata", "expected"), [
    ("changes_requested", {"categories": ["tests", "unknown"], "lesson": "x" * 301}, ["category", "lesson"]),
    ("changes_requested", {"lesson": "one\ntwo"}, ["categories", "lesson"]),
    ("pass", {"open_issues": [{}, {"for": "bad target", "text": "bad"}, {"text": "x" * 2001},
                              *[{"text": str(i)} for i in range(21)]]},
     ["open_issues[0]", "open_issues[1]", "open_issues[2]", "surplus"]),
])
def test_review_metadata_warnings_preserve_verdict(planner_env: PipelineEnv, verdict: str,
                                                   metadata: dict, expected: list[str]) -> None:
    env = planner_env
    record = env.run()
    answer = {"verdict": verdict, "comments": "Fix it.", "notes": "Decision.", **metadata}
    with patch.object(planner, "extract_answer", return_value=answer) as extract:
        review = planner.review_task(env.config, env.store, record.id)
    assert extract.call_count == 1 and len(history(env)) == 1
    event, = record.events.read({"planner"})
    assert event["ok"] and event["verdict"] == review.verdict == verdict
    assert len(event["warnings"]) == len(expected)
    for warning, field in zip(event["warnings"], expected):
        assert field in warning
    planner.apply_review(env.config, env.store, record.id, review)
    applied, = record.events.read({"review"})
    assert applied["verdict"] == verdict
    if verdict == "pass":
        assert applied["open_issues"] == [{"for": None, "text": str(i)} for i in range(20)]
    else:
        assert applied["categories"] == (["tests", "other"] if "categories" in metadata else ["other"])
        assert "lesson" not in applied and not review.lesson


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
    assert "Do not ask the coding agent to run the full test suite or the project's checks." in prompt
    assert "You may name individual test files that cover the change." in prompt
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


@pytest.mark.parametrize("worker", [False, True], ids=["planner", "worker"])
def test_invalid_answer_retry_veto(planner_env: PipelineEnv, worker: bool) -> None:
    env = planner_env
    seen: list[planner.PlannerUsage] = []

    def deny(usage: planner.PlannerUsage) -> bool:
        seen.append(usage)
        return False

    with pytest.raises(planner.PlannerError) as error:
        if worker:
            record = env.run()
            env.config.roles.reviewer = ReviewerConfig("deep")
            env.config.codex.env["FAKE_CODEX_MODE"] = "review-retry"
            planner.review_task(env.config, env.store, record.id, can_retry=deny)
        else:
            set_mode(env, "retry")
            draft(env, can_retry=deny)
    assert error.value.kind == "budget" and seen == [error.value.usage]
    assert seen[0].session and seen[0].tokens_in > 0
    if worker:
        assert len(env.history()) == 2  # Coding and a single review.
    else:
        assert len(history(env)) == 1


@pytest.mark.parametrize("first,second,partial", [(None, 0.25, 0.25), (0.5, None, 0.5), (None, None, None)])
def test_retry_unknown_cost(planner_env: PipelineEnv, first: float | None,
                            second: float | None, partial: float | None) -> None:
    set_mode(planner_env, "retry")
    original = planner._usage
    prices = iter([first, second])

    def usage(result: dict, duration: float) -> planner.PlannerUsage:
        return original(dict(result, total_cost_usd=next(prices)), duration)

    with patch.object(planner, "_usage", usage):
        total = draft(planner_env).usage
    assert total.tokens_in == 216 and total.cost_usd is None and total.partial_cost_usd == partial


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
    assert error.value.kind == "other" and error.value.reset_at is None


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
        with pytest.raises(planner.PlannerError, match="aborted" if cancel else "timed out") as error:
            draft(planner_env, abort=abort)
        assert error.value.kind == "other"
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
    assert received["argv"] == planner.build_args(env.config.planner)[1:]
    assert not {"worker", "profile", "model", "same_model"} & event.keys()
    assert not (record.dir / "review-runs").exists()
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


@pytest.mark.parametrize("profile,mode,verdict", [
    ("quick", "review-pass", "pass"), ("deep", "review-changes", "changes_requested"),
])
def test_codex_review(pipeline_env: PipelineEnv, profile: str, mode: str, verdict: str) -> None:
    env = pipeline_env
    record = env.run()
    env.config.roles.reviewer = ReviewerConfig(profile)
    env.config.codex.env["FAKE_CODEX_MODE"] = mode
    pids: list[int] = []
    review = planner.review_task(env.config, env.store, record.id, on_spawn=pids.append)
    assert review.verdict == verdict and len(pids) == 1
    request = env.history()[-1]
    pack, = record.events.read({"pack"})
    assert request["stdin"] == (record.dir / pack["path"]).read_text(encoding="utf-8")
    assert Path(request["cwd"]) == Path(record.meta["worktree"])
    assert "sandbox_mode=read-only" in request["argv"] and f"fake-{profile}" in request["argv"]
    run = record.dir / "review-runs" / f"r{record.round}.1"
    assert (run / "r1.codex.jsonl").is_file() and (run / "r1.final.md").is_file()
    event, = record.events.read({"planner"})
    assert event["ok"] and event["verdict"] == verdict
    assert (event["worker"], event["profile"], event["model"]) == ("codex", profile, f"fake-{profile}")
    assert event["same_model"] is (profile == "quick")
    assert event["cost_usd"] is None
    planner.apply_review(env.config, env.store, record.id, review)
    assert record.events.read({"review"})[-1]["by"] == "planner"
    assert env.store.load(record.id).state == (
        State.AWAITING_HUMAN if verdict == "pass" else State.CHANGES_REQUESTED
    )


@pytest.mark.parametrize("mode", ["review-retry", "review-invalid"])
def test_codex_review_retry(pipeline_env: PipelineEnv, mode: str) -> None:
    env = pipeline_env
    record = env.run()
    env.config.roles.reviewer = ReviewerConfig("deep")
    env.config.codex.env["FAKE_CODEX_MODE"] = mode
    if mode == "review-invalid":
        with pytest.raises(planner.PlannerError, match="verdict") as error:
            planner.review_task(env.config, env.store, record.id)
        usage = error.value.usage
    else:
        usage = planner.review_task(env.config, env.store, record.id).usage
    assert (usage.tokens_in, usage.tokens_cached_in, usage.tokens_out) == (180, 22, 26)
    _, first, second = env.history()
    assert first["argv"][1] != "resume" and second["argv"][1] == "resume"
    assert second["argv"][-2] == usage.session and "sandbox_mode=read-only" in second["argv"]
    assert second["stdin"].startswith("Your reply was not valid JSON for the required schema: verdict")
    run = record.dir / "review-runs" / f"r{record.round}.1"
    assert (run / "r2.final.md").is_file()
    started = json.loads((run / "r1.codex.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert started["thread_id"] == usage.session
    total = json.loads((run / "r2.codex.jsonl").read_text(encoding="utf-8").splitlines()[-1])["usage"]
    assert usage.tokens_in + usage.tokens_cached_in == total["input_tokens"]
    assert usage.tokens_cached_in == total["cached_input_tokens"]
    assert usage.tokens_out == total["output_tokens"]
    event, = record.events.read({"planner"})
    assert event["tokens_in"] == 180 and event["ok"] is (mode == "review-retry")


def short_review_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def run_with_short_timeout(*args: Any, **kwargs: Any) -> ProcResult:
        if args[0][1] == "app-server":
            return run_streaming(*args, **kwargs)
        assert kwargs["timeout_s"] == 3 * 60
        kwargs["timeout_s"] = 2
        return run_streaming(*args, **kwargs)

    monkeypatch.setattr(codex, "run_streaming", run_with_short_timeout)


@pytest.mark.parametrize("mode,path", [
    ("review-edit", "answer.txt"), ("review-add", "extra.txt"),
    ("review-commit", "HEAD"), ("review-edit-timeout", "answer.txt"),
])
def test_review_invalidates_checks(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                   mode: str, path: str) -> None:
    env = pipeline_env
    env.config.project("demo").checks = [CheckSpec("demo", env.command)]
    record = env.run()
    env.config.roles.reviewer = ReviewerConfig("deep", timeout_min=3)
    env.config.codex.env["FAKE_CODEX_MODE"] = mode
    with monkeypatch.context() as patch:
        short_review_timeout(patch)
        with pytest.raises(planner.PlannerError, match="reviewer_changed_worktree") as error:
            planner.review_task(env.config, env.store, record.id)
    assert env.store.load(record.id).state == State.FAILED
    assert record.events.read({"state"})[-1]["reason"] == "reviewer_changed_worktree"
    assert record.events.read({"error"})[-1]["paths"] == [path]
    assert "reviewer_changed_worktree" in (record.dir / "report.md").read_text(encoding="utf-8")
    assert not record.events.read({"review"})
    event, = record.events.read({"planner"})
    assert not event["ok"] and event["verdict"] is None
    assert event["tokens_in"] == error.value.usage.tokens_in == (0 if mode.endswith("timeout") else 90)
    ops.reopen(env.config, env.store, record.id, by="cli", launch=lambda task: 0,
               run_schedule=lambda config, store, launch: [])
    reopened = pipeline.drive_task(env.config, env.store.load(record.id))
    assert reopened.state == State.AWAITING_REVIEW
    assert len(reopened.events.read({"agent_turn"})) == 1
    if path == "HEAD":
        # The existing audit blocks validation while a foreign commit is present.
        assert reopened.events.read({"audit"})[-1]["head_moved"]
        assert reopened.events.read({"state"})[-1]["reason"] == "audit_violation"
    else:
        assert [e["round"] for e in reopened.events.read({"check"})] == [1, 2]
        assert path in reopened.events.read({"audit"})[-1]["changed"]
        if path == "answer.txt":
            assert (Path(record.meta["worktree"]) / path).read_bytes() == b"fixed\n\n"


@pytest.mark.parametrize("mode,message", [
    ("review-timeout", "timed out"), ("abort", "aborted"),
    ("quota", "429 Too Many Requests"), ("sandbox_error", "Setup helper"),
    ("unavailable", "at capacity"), ("fail", "Fake turn failed"),
])
def test_failed_reviewer_turn(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                              mode: str, message: str) -> None:
    env = pipeline_env
    record = env.run()
    env.config.roles.reviewer = ReviewerConfig("deep", timeout_min=3)
    env.config.codex.env.update(FAKE_CODEX_MODE="review-timeout" if mode == "abort" else mode,
                                FAKE_CODEX_QUOTA_MESSAGE="429 Too Many Requests; try again in 5 min")
    short_review_timeout(monkeypatch)
    abort = threading.Event()

    def spawned(pid: int) -> None:
        if mode == "abort":
            abort.set()

    with pytest.raises(planner.PlannerError, match=message) as error:
        planner.review_task(env.config, env.store, record.id, abort=abort, on_spawn=spawned)
    assert error.value.kind == (mode if mode in {"quota", "unavailable"} else "other")
    if mode == "quota":
        assert isinstance(error.value, planner.ReviewerQuotaError)
        assert error.value.reset_at is not None
    assert env.store.load(record.id).state == State.AWAITING_REVIEW
    event, = record.events.read({"planner"})
    assert not event["ok"] and message in event["error"] and event["worker"] == "codex"
    if mode == "unavailable":
        assert event["tokens_in"] == error.value.usage.tokens_in == 4


def test_reviewer_checks_quota_before_turn(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    record = env.run()
    env.config.roles.reviewer = ReviewerConfig("deep")
    reset = datetime.now().astimezone().replace(microsecond=0) + timedelta(minutes=9)
    env.config.codex.env["FAKE_CODEX_RATE_LIMITS"] = json.dumps({
        "primary": {"usedPercent": 100, "resetsAt": int(reset.timestamp())},
    })
    with pytest.raises(planner.ReviewerQuotaError, match="primary") as error:
        planner.review_task(env.config, env.store, record.id)
    assert error.value.reset_at == reset and error.value.usage.cost_usd == 0
    block = worker_block(env.config.server.data_dir, "codex", datetime.now().astimezone())
    assert block and block.until == reset + timedelta(seconds=env.config.limits.quota_margin_s)
    assert len(env.history()) == 1 and env.store.load(record.id).state == State.AWAITING_REVIEW


def test_changed_review_waits_for_busy_queue(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    record = env.run()
    env.config.roles.reviewer = ReviewerConfig("deep")
    env.config.codex.env["FAKE_CODEX_MODE"] = "review-edit"
    waiting = threading.Event()
    abort = threading.Event()

    class ShortSchedulerLock(scheduler.SchedulerLock):
        def __init__(self, data_dir: Path, *, timeout: float | None = 5.0) -> None:
            super().__init__(data_dir, timeout=None if timeout is None else 0.05)

        def _remove_stale(self) -> None:
            waiting.set()
            super()._remove_stale()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with scheduler.SchedulerLock(env.config.server.data_dir) as held:
            assert held.acquired
            monkeypatch.setattr(scheduler, "SchedulerLock", ShortSchedulerLock)
            result = pool.submit(planner.review_task, env.config, env.store, record.id, abort=abort)
            assert waiting.wait(10), "reviewer never contended for the queue lock"
            abort.set()
            assert not wait([result], timeout=0.2).done
        with pytest.raises(planner.PlannerError, match="reviewer_changed_worktree"):
            result.result(timeout=5)

    assert env.store.load(record.id).state == State.FAILED
    assert record.events.read({"state"})[-1]["reason"] == "reviewer_changed_worktree"
    assert record.events.read({"error"})[-1]["paths"] == ["answer.txt"]
    assert not record.events.read({"planner"})[-1]["ok"]


@pytest.mark.parametrize("failure", [
    scheduler.SchedulerError("lock unavailable"), ops.OpsError("queue unavailable", 409),
    RuntimeError("report unavailable"),
])
def test_changed_review_recording_failure(pipeline_env: PipelineEnv, failure: Exception) -> None:
    env = pipeline_env
    record = env.run()
    env.config.roles.reviewer = ReviewerConfig("deep")
    env.config.codex.env["FAKE_CODEX_MODE"] = "review-add"
    with patch.object(ops, "fail_review", side_effect=failure):
        with pytest.raises(planner.PlannerError) as error:
            planner.review_task(env.config, env.store, record.id)
    event, = record.events.read({"planner"})
    assert not event["ok"] and event["verdict"] is None
    assert event["tokens_in"] == error.value.usage.tokens_in == 90
    for detail in ("reviewer_changed_worktree", "extra.txt", str(failure)):
        assert detail in str(error.value) and detail in event["error"]
    assert not record.events.read({"review"})


def test_unsupported_reviewer(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    record = env.run()
    env.config.workers["agy"] = AntigravityConfig("agy")
    env.config.profiles["review"] = Profile("review", "demo", "high", "agy")
    env.config.roles.reviewer = ReviewerConfig("review")
    pids: list[int] = []
    with pytest.raises(planner.PlannerError, match="read-only"):
        planner.review_task(env.config, env.store, record.id, on_spawn=pids.append)
    assert not pids and not (record.dir / "review-runs").exists()
    assert not record.events.read({"planner"})[-1]["ok"]


def test_claude_code_reviewer(planner_env: PipelineEnv) -> None:
    env = planner_env
    record = env.run()
    log = env.root / "claude.json"
    env.config.workers["claude"] = ClaudeCodeConfig(
        "claude", env.config.planner.executable, [], permission_mode="acceptEdits",
        env={"FAKE_CLAUDE_MODE": "review-pass", "FAKE_CLAUDE_LOG": str(log)},
    )
    env.config.profiles["review"] = Profile("review", "fake-quick", "high", "claude")
    env.config.roles.reviewer = ReviewerConfig("review")
    review = planner.review_task(env.config, env.store, record.id)
    assert review.verdict == "pass" and review.usage.cost_usd == 0.0123
    assert review.usage.tokens_in == 108 and review.usage.tokens_cached_in == 11
    argv = json.loads(log.read_text(encoding="utf-8"))["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "default"
    assert "stream-json" in argv and "--disallowedTools" in argv
    event, = record.events.read({"planner"})
    assert event["worker"] == "claude" and not event["same_model"]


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


@pytest.mark.parametrize("mode", ["error", "nonzero", "no-result"])
@pytest.mark.parametrize(("diagnostic", "kind"), [
    ("overloaded 529, 429 rate limit, resets at 2099-01-01T00:00:00Z", "quota"),
    ("Connection refused", "unavailable"),
    ("Authentication failed (401)", "other"),
])
def test_planner_failure_kind(planner_env: PipelineEnv, mode: str, diagnostic: str, kind: str) -> None:
    env = planner_env
    set_mode(env, mode)
    env.config.planner.env["FAKE_CLAUDE_ERROR" if mode == "error" else "FAKE_CLAUDE_STDERR"] = diagnostic
    with pytest.raises(planner.PlannerError) as error:
        draft(env)
    assert error.value.kind == kind
    assert len(history(env)) == 1
    if kind == "quota":
        assert error.value.reset_at is not None and error.value.reset_at.year == 2099
    else:
        assert error.value.reset_at is None


@pytest.mark.parametrize("role", [False, True])
@pytest.mark.parametrize(("message", "kind"), [
    ("No credits", "quota"), ("POOL FULL", "unavailable"), ("503", "unavailable"),
    ("Usage: claude -p", "other"), ("", "success"),
])
def test_claude_review_classification(planner_env: PipelineEnv, role: bool, message: str, kind: str) -> None:
    env = planner_env
    record = env.run()
    settings = replace(env.config.planner, quota_patterns=["no credits"], unavailable_patterns=["pool full"])
    env.config.planner = settings
    settings.env.update(FAKE_CLAUDE_MODE="error" if message else "review-limits", FAKE_CLAUDE_ERROR=message)
    if not message:
        settings.env["FAKE_CLAUDE_STDERR"] = "429 rate limit"
    if role:
        env.config.workers["claude"] = ClaudeCodeConfig("claude", settings.executable, [], env=settings.env)
        env.config.profiles["review"] = Profile("review", "demo", "high", "claude")
        env.config.roles.reviewer = ReviewerConfig("review")
    if message:
        with pytest.raises(planner.PlannerError) as error:
            planner.review_task(env.config, env.store, record.id)
        assert error.value.kind == kind and error.value.usage.tokens_in == 108
    else:
        review = planner.review_task(env.config, env.store, record.id)
        assert review.verdict == "pass" and "429 rate limit" in review.notes


@pytest.mark.parametrize("message", [
    "overloaded_error", "529", "500", "502", "503", "504", "Connection reset by peer",
    "connection refused", "Connection timed out", "network is unreachable", "ENOTFOUND", "EAI_AGAIN", "EHOSTUNREACH",
])
def test_unavailable_diagnostics(tmp_path: Path, message: str) -> None:
    kind, reset, _ = claude_failure([message], tmp_path / "demo.stderr")
    assert kind == "unavailable" and reset is None


def test_quota_precedes_unavailable_across_streams(tmp_path: Path) -> None:
    stderr = tmp_path / "demo.stderr"
    stderr.write_text("429 retry in 5 min", encoding="utf-8")
    kind, reset, _ = claude_failure(["overloaded"], stderr)
    assert kind == "quota" and reset is not None


@pytest.mark.parametrize("worker", [False, True], ids=["planner", "worker"])
@pytest.mark.parametrize("mode", ["mixed", "malformed", "missing", "changes"])
def test_headless_carried_answers_never_retry(planner_env: PipelineEnv, worker: bool, mode: str) -> None:
    env = planner_env
    record = env.run()
    if worker:
        env.config.roles.reviewer = ReviewerConfig("deep")
        env.config.codex.env["FAKE_CODEX_MODE"] = "review-pass"
    notes = [CarriedIssue("A", record.id, str(n), f"A#{n}") for n in range(1, 4)]
    record.events.append("pack", role="worker", carried=[i.as_event() for i in notes])
    valid = dict(id="A#1", status="resolved", reason="Tests pass")
    conflict = dict(valid, id="A#2")
    answer: dict = dict(verdict="pass", comments="Fix it.", notes="Checked.")
    if mode == "mixed":
        answer["carried"] = [valid, conflict, dict(conflict, status="open"), None,
                             dict(valid, id="A#4"), dict(valid, id="A#3", reason=""),
                             dict(valid, status=[])]
    elif mode == "malformed":
        answer["carried"] = "bad"
    elif mode == "changes":
        answer.update(verdict="changes_requested", carried=[valid], categories=["tests"])
    with patch.object(planner, "extract_answer", return_value=answer) as extract:
        review = planner.review_task(env.config, env.store, record.id)
    assert extract.call_count == 1
    assert review.carried == ([valid] if mode == "mixed" else [])
    event, = record.events.read({"planner"})
    assert bool(event.get("warnings")) == (mode != "missing")
    if mode == "mixed":
        assert len(event["warnings"]) == 5
    planner.apply_review(env.config, env.store, record.id, review)
    applied, = record.events.read({"review"})
    assert applied.get("carried", []) == ([dict(valid, hash=notes[0].hash)] if mode == "mixed" else [])
