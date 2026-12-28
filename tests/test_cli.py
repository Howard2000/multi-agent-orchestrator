from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from io import StringIO
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from orch import autopilot, cli, integration, pipeline, rejections
from orch.cli import main
from orch.config import Config
from orch.quota import block_worker
from orch.states import State
from orch.store import TaskRecord
from orch.taskspec import parse_task
from orch.worktree import git
from test_approve import allow_yes, ready
from test_autopilot import Scenario, plan
from test_home import isolated
from test_pipeline import PipelineEnv, pipeline_env  # Shared offline integration fixture.
from test_planner import history, make_plan, planner_env


def invoke(env: PipelineEnv, *args: str) -> int:
    return main(["--config", str(env.config.path), *args])


def test_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    output = capsys.readouterr().out
    assert "autopilot" in output and "_autopilot" not in output
    assert "run" in output and "abort" in output
    assert "approve" in output and "clean" in output and "_drive" not in output and "review" in output


def test_install_commands_before_config(isolated: Path) -> None:
    config = ["--config", str(isolated / "missing.yaml")]
    with patch.object(cli.agent_setup, "setup") as setup:
        assert main([*config, "setup", "--yes", "--remove", "--dry-run"]) == 0
        setup.assert_called_once_with(yes=True, remove=True, dry_run=True)
    with patch.object(cli.upgrade, "upgrade") as upgrade:
        assert main([*config, "upgrade", "--source", "demo.whl"]) == 0
        upgrade.assert_called_once_with("demo.whl")


def test_stats_checks_cli(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state="merged", created="2026-11-02T10:00:00+08:00")
    record.events.append("check", name="unit", exit=1)
    record.events.append("check", name="unit", ok=True, attempts=2, flaky=True)
    args = ("stats", "--checks", "--project", "demo", "--since", "2026-11-02")
    assert invoke(env, *args) == 0
    assert capsys.readouterr().out.splitlines() == ["PROJECT\tCHECK\tRUNS\tFAILURES\tFLAKY", "demo\tunit\t2\t1\t1"]
    assert invoke(env, *args, "--json") == 0
    assert json.loads(capsys.readouterr().out) == {
        "checks": [{"project": "demo", "check": "unit", "runs": 2, "failures": 1, "flaky": 1}]}
    assert invoke(env, "stats", "--checks", "--since", "2026-11-03") == 0
    assert capsys.readouterr().out == "No checks.\n"
    for by in ("profile", "tag", "profile,tag"):
        with pytest.raises(SystemExit) as exc:
            invoke(env, "stats", "--by", by, "--checks")
        assert exc.value.code == 2
        error = capsys.readouterr().err
        assert "--by" in error and "--checks" in error


def test_stats_cli(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state="merged", tags=["core", "ui"], created="2026-11-02T10:00:00+08:00")
    record.events.append("agent_turn", tokens_in=100, tokens_cached_in=30, tokens_out=10)
    record.events.append("review", verdict="pass")
    with record.events.path.open("a", encoding="utf-8") as stream:
        stream.write('{"type": "state", "to": "queued", "ts": "2026-11-02T10:00:00+08:00"}\n')
        stream.write('{"type": "state", "to": "awaiting_human", "ts": "2026-11-02T11:02:30+08:00"}\n')

    assert invoke(env, "stats", "--project", "demo", "--since", "2026-11-02") == 0
    rows = capsys.readouterr().out.splitlines()
    assert rows[0] == "PROFILE\tTAG\tTASKS\tMERGED\tREJECT%\tTOKENS/MERGED\tWALL/MERGED\tTURNS/MERGED"
    assert rows[1].split("\t")[:7] == ["quick", "core", "1", "1", "0%", "80", "1h02m"]
    assert rows[-1].split("\t")[:4] == ["TOTAL", "", "1", "1"]

    assert invoke(env, "stats", "--by", "profile") == 0
    rows = capsys.readouterr().out.splitlines()
    assert rows[0].split("\t")[:2] == ["PROFILE", "TASKS"]
    assert rows[-1].split("\t")[:3] == ["TOTAL", "1", "1"]

    assert invoke(env, "stats", "--json") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["by"] == ["profile", "tag"]
    assert [group["key"] for group in result["groups"]] == [
        {"profile": "quick", "tag": "core"}, {"profile": "quick", "tag": "ui"},
    ]
    assert result["total"]["key"] == {} and result["total"]["tasks"] == 1
    assert result["total"]["total_tokens"] == 80


def test_stats_cli_empty_and_invalid_filters(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    assert invoke(env, "stats") == 0
    assert capsys.readouterr().out == "No tasks.\n"

    assert invoke(env, "stats", "--json", "--by", "tag") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["by"] == ["tag"] and result["groups"] == [] and result["total"]["tasks"] == 0

    assert invoke(env, "stats", "--project", "missing") == 2
    assert "unknown project 'missing'" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        invoke(env, "stats", "--since", "2026-02-30")
    assert exc.value.code == 2
    assert "--since: expected a date in YYYY-MM-DD format" in capsys.readouterr().err


def test_review_pass_and_approval_findings(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.run()
    record.events.append("audit", round=record.round, violations=["Forbidden paths changed: protected.txt"])
    assert invoke(env, "review", record.id, "--pass") == 0
    assert "permits no violations" in capsys.readouterr().out
    assert not record.events.read({"review"})[-1].get("permits")
    monkeypatch.setattr(cli.sys, "stdin", StringIO())
    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)

    def confirm(prompt: str) -> str:
        assert "Forbidden paths changed: protected.txt" in capsys.readouterr().out
        return record.id

    monkeypatch.setattr("builtins.input", confirm)
    assert invoke(env, "approve", record.id) == 0
    assert "protected.txt" in record.events.read({"human"})[-1]["permits"][0]


def test_review_cli_records_categories(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state=State.AWAITING_REVIEW.value)
    comments = env.root / "comments.md"
    comments.write_text("Fix it.", encoding="utf-8")
    monkeypatch.setattr(cli, "_launch_driver", lambda config, candidate: 12345)

    before = record.events.read()
    with pytest.raises(SystemExit) as exc:
        invoke(env, "review", record.id, "--pass", "--category", "tests")
    assert exc.value.code == 2
    assert "--category and --lesson require --request-changes" in capsys.readouterr().err
    assert invoke(env, "review", record.id, "--request-changes", str(comments), "--category", "unknown") == 2
    assert ", ".join(rejections.CATEGORIES) in capsys.readouterr().err
    assert env.store.load(record.id).state == State.AWAITING_REVIEW
    assert record.events.read() == before

    assert invoke(env, "review", record.id, "--request-changes", str(comments),
                  "--category", "tests,scope", "--category", "tests", "--lesson", "x") == 0
    event, = record.events.read({"review"})
    assert event["categories"] == ["tests", "scope"] and event["lesson"] == "x"


def _recurring_rejections(env: PipelineEnv) -> None:
    spec = parse_task(env.spec)
    for task_id, state in (("T1", State.CHANGES_REQUESTED), ("T2", State.MERGED), ("T3", State.DRAFT)):
        record = env.store.create(replace(spec, id=task_id), "quick")
        record.update(state=state.value, created="2026-11-02T10:00:00+08:00")
        record.events.append("review", verdict="changes_requested", categories=["tests"], lesson="Cover edge cases.")


def test_rejections_cli(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    _recurring_rejections(env)
    assert invoke(env, "rejections", "demo") == 0
    assert capsys.readouterr().out.splitlines() == [
        "CATEGORY\tREJECTIONS\tTASKS\tRECURRING",
        "tests\t2\t2\tyes",
        "Suggested standing rules:",
        "- Cover edge cases.",
    ]

    assert invoke(env, "rejections", "demo", "--json", "--since", "2026-11-02") == 0
    assert json.loads(capsys.readouterr().out) == {
        "project": "demo", "since": "2026-11-02", "min_tasks": 2,
        "categories": [{"category": "tests", "rejections": 2, "tasks": ["T1", "T2"], "recurring": True,
                        "lessons": ["Cover edge cases."]}],
        "suggested_rules": ["Cover edge cases."],
    }
    assert invoke(env, "rejections", "demo", "--since", "2026-11-03") == 0
    assert capsys.readouterr().out == "No rejections.\n"


def test_stats_and_rejections_cli_skip_unreadable_metadata(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    _recurring_rejections(env)
    commands = [("stats",), ("rejections", "demo"), ("stats", "--json"), ("rejections", "demo", "--json")]
    expected = []
    for args in commands:
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            assert invoke(env, *args) == 0
        expected.append(stdout.getvalue())
        assert stderr.getvalue() == ""

    bad = env.store.create(replace(parse_task(env.spec), id="bad"), "quick")
    (bad.dir / "meta.json").write_text("{", encoding="utf-8")
    for args, baseline in zip(commands, expected, strict=True):
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            assert invoke(env, *args) == 0
        output = stdout.getvalue()
        assert output == baseline
        assert stderr.getvalue() == "warning: skipped 1 task(s) with unreadable metadata: bad\n"
        if "--json" in args:
            assert isinstance(json.loads(output), dict)


def test_rejections_cli_empty_store_and_usage(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    assert invoke(env, "rejections", "demo") == 0
    assert capsys.readouterr().out == "No rejections.\n"
    assert invoke(env, "rejections", "missing") == 2
    assert "unknown project 'missing'" in capsys.readouterr().err
    for flag, value in (("--since", "2026-02-30"), ("--min-tasks", "0")):
        with pytest.raises(SystemExit) as exc:
            invoke(env, "rejections", "demo", flag, value)
        assert exc.value.code == 2
        assert flag in capsys.readouterr().err


@pytest.mark.parametrize("original", [b"\xef\xbb\xbf# Rules\r\n- Keep scope.\r\n", None])
def test_rejections_append_rules(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str],
                                 original: bytes | None) -> None:
    env = pipeline_env
    _recurring_rejections(env)
    rules = env.root / "standing.md"
    config = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    config["projects"]["demo"]["standing_rules"] = str(rules)
    env.config.path.write_text(yaml.safe_dump(config), encoding="utf-8")
    if original is not None:
        rules.write_bytes(original)

    assert invoke(env, "rejections", "demo") == 0
    assert "Cover edge cases." in capsys.readouterr().out
    if original is None:
        assert not rules.exists()
        expected = b"## Learned from reviews\n- Cover edge cases.\n"
    else:
        assert rules.read_bytes() == original
        expected = original + b"\r\n## Learned from reviews\r\n- Cover edge cases.\r\n"

    assert invoke(env, "rejections", "demo", "--append-rules") == 0
    assert f"Added 1 rules to {rules}" in capsys.readouterr().out
    assert rules.read_bytes() == expected
    assert invoke(env, "rejections", "demo", "--append-rules", "--json") == 0
    captured = capsys.readouterr()
    assert f"Added 0 rules to {rules}" in captured.err
    assert json.loads(captured.out)["suggested_rules"] == []
    assert rules.read_bytes() == expected


def test_rejections_append_requires_config(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    _recurring_rejections(env)
    before = sorted(env.root.rglob("*"))
    assert invoke(env, "rejections", "demo", "--append-rules") == 2
    assert "standing_rules is not configured" in capsys.readouterr().err
    assert sorted(env.root.rglob("*")) == before


def test_planner_spec_cli(planner_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = planner_env
    make_plan(env)
    destination = env.config.project("demo").tasks_dir / "T2.md"
    assert invoke(env, "planner", "spec", "demo", "T2", "--base", "dev/M1") == 0
    printed = capsys.readouterr().out
    assert "milestone: M1" in printed and "base_branch: dev/M1" in printed
    assert not destination.exists()

    assert invoke(env, "planner", "spec", "demo", "T2", "--write") == 0
    assert capsys.readouterr().out.strip() == str(destination)
    spec = parse_task(destination)
    assert spec.milestone == "M1" and spec.depends_on == ["T1"]
    assert '"title": "Plan title"' in history(env)[-1]["stdin"]
    assert invoke(env, "planner", "spec", "demo", "T2", "--write") == 2
    assert "already exists" in capsys.readouterr().err
    assert len(history(env)) == 2

    assert invoke(env, "planner", "spec", "demo", "T2", "--write", "--force",
                  "--title", "Overridden title", "--milestone", "M2",
                  "--depends-on", "T3", "T4", "--base", "dev/M2") == 0
    capsys.readouterr()
    assert "Overridden title" in history(env)[-1]["stdin"]
    spec = parse_task(destination)
    assert (spec.milestone, spec.depends_on, spec.base_branch) == ("M2", ["T3", "T4"], "dev/M2")
    assert invoke(env, "planner", "spec", "demo", "T9") == 2
    assert "--title" in capsys.readouterr().err


@pytest.mark.parametrize("as_json", [False, True])
def test_planner_review_cli_apply(planner_env: PipelineEnv, capsys: pytest.CaptureFixture[str],
                                  as_json: bool) -> None:
    env = planner_env
    config = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    config["planner"]["env"]["FAKE_CLAUDE_MODE"] = "review-pass"
    env.config.path.write_text(yaml.safe_dump(config), encoding="utf-8")
    record = env.run()
    assert invoke(env, "planner", "review", record.id, "--json") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["verdict"] == "pass" and result["usage"]["tokens_in"] == 108
    assert "applied" not in result
    assert env.store.load(record.id).state == State.AWAITING_REVIEW

    flags = ["--json"] if as_json else []
    assert invoke(env, "planner", "review", record.id, "--apply", *flags) == 0
    out = capsys.readouterr().out
    notes = "The change covers the requirement."
    if as_json:
        result = json.loads(out)
        assert set(result) == {"verdict", "comments", "notes", "usage", "applied"}
        assert result["notes"] == notes
        assert result["applied"] == {"id": record.id, "state": "awaiting_human"}
    else:
        assert out.startswith(f"pass\nNotes:\n{notes}\nUsage:")
        assert out.splitlines()[-1] == f"{record.id}: awaiting_human"
    assert env.store.load(record.id).state == State.AWAITING_HUMAN
    review, = record.events.read({"review"})
    assert review["by"] == "planner"
    assert (record.dir / "planner_notes.md").read_text(encoding="utf-8") == notes


@pytest.mark.parametrize("as_json", [False, True])
def test_planner_review_cli_apply_launches_rework(planner_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str], as_json: bool) -> None:
    env = planner_env
    config = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    config["planner"]["env"]["FAKE_CLAUDE_MODE"] = "review-changes"
    env.config.path.write_text(yaml.safe_dump(config), encoding="utf-8")
    record = env.run()
    launched: list[str] = []

    def launch(config: Config, candidate: TaskRecord) -> int:
        assert candidate.state == State.CHANGES_REQUESTED
        launched.append(candidate.id)
        return 123

    monkeypatch.setattr(cli, "_launch_driver", launch)
    flags = ["--json"] if as_json else []
    assert invoke(env, "planner", "review", record.id, "--apply", *flags) == 0
    assert launched == [record.id]
    out = capsys.readouterr().out
    if as_json:
        result = json.loads(out)
        assert set(result) == {"verdict", "comments", "notes", "usage", "categories", "applied"}
        assert result["categories"] == ["other"]
        assert result["verdict"] == "changes_requested"
        assert result["comments"] == "Handle the edge case."
        assert result["applied"] == {"id": record.id, "state": "changes_requested", "pid": 123,
                                     "log": str(record.dir / "driver.log")}
    else:
        assert out.startswith("changes_requested\nComments:\nHandle the edge case.\nUsage:")
        assert out.splitlines()[-1] == f"{record.id}: changes_requested (pid 123)"


def test_quota_listing_clear_and_status(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.transition(State.QUEUED)
    assert invoke(env, "quota") == 0
    output = capsys.readouterr().out
    assert "No worker quota blocks." in output and "codex\tfalse\tunknown" in output

    until = datetime.now().astimezone() + timedelta(hours=1)
    block_worker(env.config.server.data_dir, "codex", until, "Rate limit reached", "T0")
    assert invoke(env, "quota") == 0
    assert capsys.readouterr().out.splitlines()[:2] == [
        "WORKER\tUNTIL\tTASK\tMESSAGE", f"codex\t{until.isoformat()}\tT0\tRate limit reached",
    ]
    assert invoke(env, "quota", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["blocks"][0]["until"] == until.isoformat()
    assert data["workers"]["codex"] == {"use_credits": False, "remaining_quota": None}
    assert invoke(env, "status") == 0
    assert capsys.readouterr().out.splitlines()[-1].endswith("\tQUOTA")
    assert invoke(env, "quota", "--clear", "codex") == 0
    cleared = capsys.readouterr().out
    assert "Cleared quota block for codex." in cleared and "pause again" in cleared and "use_credits" in cleared
    assert invoke(env, "status") == 0
    assert capsys.readouterr().out.splitlines()[-1].endswith("\tWAITING")


def test_quota_readable_and_unused_workers(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    path = env.config.path
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["workers"] = {"toy": {"type": "antigravity"}}
    raw["codex"].update(use_credits=True, env={"FAKE_CODEX_RATE_LIMITS": json.dumps({
        "primary": {"usedPercent": 45, "windowDurationMins": 180, "resetsAt": 1800000000},
        "secondary": {"usedPercent": 72, "windowDurationMins": 10080, "resetsAt": 1800500000},
        "credits": {"hasCredits": True, "unlimited": False, "balance": "4.75"},
    })})
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert invoke(env, "quota") == 0
    text = capsys.readouterr().out
    reset = datetime.fromtimestamp(1800500000).astimezone().isoformat()
    for term in ("toy\tfalse\tunknown", "codex\ttrue", "45%", "72%", "4.75", reset):
        assert term in text
    assert invoke(env, "quota", "--json") == 0
    output = capsys.readouterr().out
    assert "demo-private-detail" not in output
    workers = json.loads(output)["workers"]
    assert workers["toy"]["remaining_quota"] is None
    assert workers["codex"]["use_credits"] is True
    quota = workers["codex"]["remaining_quota"]
    assert quota["windows"][1]["resets_at"] == reset and quota["credits"]["balance"] == "4.75"


def test_run_status_report_diff_abort(pipeline_env: PipelineEnv,
                                    capsys: pytest.CaptureFixture[str],
                                    monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    monkeypatch.setenv("FAKE_CODEX_WRITE_TEMP", "1")
    worker = pipeline.get_worker(pipeline_env.config, pipeline_env.config.profile("quick"))
    original = worker.run_turn
    observed: list[str] = []

    def turn(*args: Any, **kwargs: Any) -> Any:
        # Transitions must already be printed before the worker finishes.
        observed.append(capsys.readouterr().out)
        return original(*args, **kwargs)

    monkeypatch.setattr(pipeline, "get_worker", lambda config, profile:
                        SimpleNamespace(name=profile.worker, run_turn=turn))
    assert invoke(env, "run", str(env.spec), "--profile", "deep") == 0
    assert "preparing -> coding" in observed[0]
    assert "coding -> awaiting_review" in capsys.readouterr().out
    assert invoke(env, "status") == 0
    output = capsys.readouterr().out
    assert "ID\tSTATE\tPROFILE\tROUND\tUPDATED" in output
    assert "T1\tawaiting_review\tdeep\t1" in output
    assert invoke(env, "status", "--json") == 0
    records = json.loads(capsys.readouterr().out)
    assert len(records) == 1 and records[0]["id"] == "T1"
    assert invoke(env, "status", "T1", "--json") == 0
    status = json.loads(capsys.readouterr().out)
    assert status["meta"]["state"] == "awaiting_review"
    assert status["events"] == env.store.load("T1").events.tail(10)
    assert invoke(env, "status", "T1") == 0
    assert "Last 10 events:" in capsys.readouterr().out
    assert invoke(env, "report", "T1") == 0
    output = capsys.readouterr().out
    assert "修复 answer" in output and "fake-deep" in output and "Diff --stat" in output
    assert invoke(env, "diff", "T1") == 0
    output = capsys.readouterr().out
    assert "-original" in output and "+fixed" in output
    assert ".orch-tmp" not in output
    assert invoke(env, "diff", "T1", "--stat") == 0
    output = capsys.readouterr().out
    assert "answer.txt" in output and "1 file changed" in output
    assert ".orch-tmp" not in output
    assert invoke(env, "abort", "T1") == 0
    assert "abandoned" in capsys.readouterr().out
    assert env.store.load("T1").state == State.ABANDONED
    assert "State: abandoned" in (env.store.tasks_dir / "T1/report.md").read_text(encoding="utf-8")


def test_run_failure(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_MODE", "fail")
    assert invoke(pipeline_env, "run", str(pipeline_env.spec)) == 1


def test_abort_running_and_terminal(pipeline_env: PipelineEnv,
                                   capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.transition(State.QUEUED)
    record.update(pid=os.getpid())
    assert invoke(env, "abort", "T1") == 0
    assert "abort requested" in capsys.readouterr().out
    assert (record.dir / "ABORT").exists()
    assert env.store.load("T1").state == State.QUEUED
    record.update(pid=None)
    record.transition(State.FAILED)
    events = record.events.read()
    assert invoke(env, "abort", "T1") == 0
    assert env.store.load("T1").state == State.FAILED and record.events.read() == events


def test_abort_dead_pid(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(pid=123456789)
    monkeypatch.setattr("orch.cli.psutil.pid_exists", lambda pid: False)
    assert invoke(env, "abort", "T1") == 0
    assert env.store.load("T1").state == State.ABANDONED
    assert not (record.dir / "ABORT").exists()


def test_config_precedence(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                           capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    monkeypatch.chdir(env.root)
    monkeypatch.setenv("ORCH_HOME", str(env.root / "home"))
    monkeypatch.delenv("ORCH_CONFIG", raising=False)
    assert main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    monkeypatch.setenv("ORCH_CONFIG", str(env.root / "missing.yaml"))
    assert main(["status"]) == 2
    assert "missing.yaml" in capsys.readouterr().err
    assert invoke(env, "status", "--json") == 0
    assert json.loads(capsys.readouterr().out) == []
    monkeypatch.setenv("ORCH_CONFIG", str(env.config.path))
    monkeypatch.chdir(env.root / "repo")
    assert main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_bad_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "bad.yaml"
    config.write_text("version: 999\n", encoding="utf-8")
    assert main(["--config", str(config), "status"]) == 2
    output = capsys.readouterr()
    assert "version" in output.err and str(config) in output.err and not output.out


def test_known_errors(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    assert invoke(env, "run", str(env.root / "missing.md")) == 2
    assert "missing.md" in capsys.readouterr().err
    assert invoke(env, "status", "missing-id") == 2
    assert "missing-id" in capsys.readouterr().err
    env.store.create(parse_task(env.spec), "quick").transition(State.QUEUED)
    assert invoke(env, "diff", "T1") == 2
    assert "no worktree" in capsys.readouterr().err
    assert invoke(env, "run", str(env.spec)) == 2
    assert "already exists" in capsys.readouterr().err



def test_pack_cli(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.run()
    record.round_path(record.round, "final.md").write_text("Worker summary.", encoding="utf-8")
    capsys.readouterr()
    for flags in ([], ["--author-summary"]):
        assert invoke(env, "pack", record.id, "--for", "review", *flags) == 0
        output = capsys.readouterr()
        event = record.events.read({"pack"})[-1]
        assert output.out == (record.dir / event["path"]).read_text(encoding="utf-8")
        assert output.out.startswith("## Instructions") and "orch review" not in output.out
        assert ("Worker summary." in output.out) == bool(flags)
        assert len(output.err.splitlines()) == 1
        assert f"orch review {record.id} --pass --notes FILE" in output.err
        assert "--request-changes FILE" in output.err
    assert env.store.load(record.id).state == State.AWAITING_REVIEW


def test_pack_cli_errors(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    for flags in ([], ["--for", "spec"]):
        with pytest.raises(SystemExit) as exc:
            invoke(env, "pack", record.id, *flags)
        assert exc.value.code == 2 and "--for" in capsys.readouterr().err
    assert invoke(env, "pack", record.id, "--for", "review") == 2
    output = capsys.readouterr()
    assert "cannot review state draft" in output.err and not output.out
    assert not record.events.read({"pack"})


def test_diff_artifact_globs(pipeline_env: PipelineEnv,
                             capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    env.config.project("demo").artifact_paths = ["**/*.obj"]
    record = env.run()
    (Path(record.meta["worktree"]) / "generated.obj").write_bytes(b"artifact")
    for args in (("diff", "T1"), ("diff", "T1", "--stat"), ("report", "T1")):
        assert invoke(env, *args) == 0
        output = capsys.readouterr().out
        assert "answer.txt" in output and "generated.obj" not in output


@pytest.mark.parametrize("mode", ["unmet", "ignore", "merged"])
def test_submit_dependencies(pipeline_env: PipelineEnv, mode: str,
                              monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from orch import cli
    from orch.taskspec import parse_task_text

    env = pipeline_env
    text = env.spec.read_text(encoding="utf-8")
    env.spec.write_text(text.replace("project: demo", "project: demo\ndepends_on: [D1, D2]"), encoding="utf-8")
    for task_id in ("D1", "D2") if mode == "merged" else ("D1",):
        dep = env.store.create(parse_task_text(
            f"---\nid: {task_id}\nproject: demo\ntitle: Dependency\n---"), "quick")
        dep.update(state="merged" if mode == "merged" else "failed")

    def launch(config: object, record: object) -> int:
        pipeline.drive_task(config, record)
        return os.getpid()

    monkeypatch.setattr(cli, "_launch_driver", launch)
    flags = ["--ignore-deps"] if mode == "ignore" else []
    assert invoke(env, "submit", str(env.spec), *flags) == (2 if mode == "unmet" else 0)
    if mode == "unmet":
        assert not (env.store.tasks_dir / "T1").exists()
        error = capsys.readouterr().err
        assert "D1" in error and "D2" in error
    else:  # "--ignore-deps" must also let the scheduler start the task
        assert env.store.load("T1").state == State.AWAITING_REVIEW
        assert env.store.load("T1").meta.get("ignore_deps") is (True if mode == "ignore" else None)


_CONSOLE_PROBE = """
import ctypes, json, subprocess, sys
kernel32, user32 = ctypes.windll.kernel32, ctypes.windll.user32
def visible():
    window = kernel32.GetConsoleWindow()
    return bool(window and user32.IsWindowVisible(window))
if sys.argv[1] == "child":
    print(json.dumps(visible()))
else:
    child = subprocess.run([sys.executable, "-c", sys.argv[3], "child"], capture_output=True, text=True)
    open(sys.argv[2], "w").write(json.dumps({"driver": visible(), "child": json.loads(child.stdout)}))
"""


@pytest.mark.skipif(os.name != "nt", reason="console windows are Windows-specific")
def test_background_driver_and_children_have_no_visible_console(tmp_path: Path) -> None:
    import subprocess
    import sys

    from orch.cli import background_options

    result = tmp_path / "console.json"
    subprocess.Popen([sys.executable, "-c", _CONSOLE_PROBE, "driver", str(result), _CONSOLE_PROBE],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     **background_options()).wait(timeout=60)
    assert json.loads(result.read_text()) == {"driver": False, "child": False}


@pytest.mark.parametrize("action", ["start", "resume", "accept"])
def test_autopilot_yes_requires_opt_in(pipeline_env: PipelineEnv, action: str,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    assert invoke(pipeline_env, "autopilot", action, "demo", "--goal", "M1", "--yes") == 2
    assert "approvals.allow_yes" in capsys.readouterr().err


@pytest.mark.parametrize("merge", [False, True])
def test_approval_action(ready: tuple, merge: bool, capsys: pytest.CaptureFixture[str],
                         monkeypatch: pytest.MonkeyPatch) -> None:
    env, record, _ = ready
    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    flags = ["--merge"] if merge else []
    assert invoke(env, "approve", record.id, *flags) == 2
    output = capsys.readouterr().out
    assert "This approves T1 in demo" in output
    assert ("and merges it into main" in output) == merge
    assert env.store.load(record.id).state == State.AWAITING_HUMAN


@pytest.fixture
def autopilot_env(pipeline_env: PipelineEnv) -> PipelineEnv:
    path = pipeline_env.config.path
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["planner"] = {"executable": sys.executable}
    raw["approvals"] = {"allow_yes": True}
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return pipeline_env


@pytest.mark.parametrize("worker,keys", [
    ("codex", "codex.wrapper or workers.codex.wrapper"),
    ("claude-code", "workers.demo.wrapper or workers.demo.executable"),
])
def test_autopilot_bad_worker_path(autopilot_env: PipelineEnv, capsys: pytest.CaptureFixture[str],
                                   worker: str, keys: str) -> None:
    env = autopilot_env
    make_plan(env)
    path = env.config.path
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    missing = str(env.root / "missing-demo-worker")
    if worker == "codex":
        raw["codex"]["wrapper"] = missing
    else:
        del raw["codex"]
        raw["workers"] = {"demo": {"type": worker, "wrapper": missing}}
        for profile in raw["profiles"].values():
            profile["worker"] = "demo"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert invoke(env, "autopilot", "start", "demo", "--yes", "--goal", "M1") == 2
    error = capsys.readouterr().err
    assert f"- {keys} ({missing}): --version failed" in error
    assert not autopilot.list_runs(env.config) and not integration.list_branches(env.config)


def test_launch_confirmation(autopilot_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                             capsys: pytest.CaptureFixture[str]) -> None:
    env = autopilot_env
    make_plan(env)
    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "m1")
    args = ["demo", "--goal", "M1", "--foreground"]
    assert invoke(env, "autopilot", "start", *args) == 2
    assert "worker_token_budget=3000000" in capsys.readouterr().out
    assert not autopilot.list_runs(env.config)
    monkeypatch.setattr("builtins.input", lambda prompt: "M1")
    assert invoke(env, "autopilot", "start", *args) == 1
    raw = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    raw["autopilot"] = {"worker_token_budget": 4000000, "max_tasks": 5}
    env.config.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert invoke(env, "autopilot", "resume", *args) == 2
    output = capsys.readouterr().out
    assert "worker_token_budget=4000000 (was 3000000)" in output
    assert "max_tasks=5 (was unlimited)" in output
    assert "planner_token_budget=2000000 (was" not in output
    assert autopilot.list_runs(env.config)[0]["budgets"]["worker_token_budget"] == 3000000


def test_autopilot_quota_notice(autopilot_env: PipelineEnv, capsys: pytest.CaptureFixture[str],
                                 monkeypatch: pytest.MonkeyPatch) -> None:
    env = autopilot_env
    make_plan(env)
    assert invoke(env, "autopilot", "start", "demo", "--yes", "--goal", "M1", "--foreground") == 1
    assert "Codex credits may be spent" in capsys.readouterr().err
    monkeypatch.setenv("FAKE_CODEX_RATE_LIMITS", '{"primary":{"usedPercent":50,"resetsAt":1800000000}}')
    assert invoke(env, "autopilot", "resume", "demo", "--yes", "--goal", "M1", "--foreground") == 1
    assert "codex remaining quota is readable" in capsys.readouterr().err


def test_autopilot_cli(autopilot_env: PipelineEnv,
                       capsys: pytest.CaptureFixture[str]) -> None:
    env = autopilot_env
    make_plan(env)
    assert invoke(env, "autopilot", "start", "demo", "--yes", "--goal", "missing", "--foreground") == 2
    assert invoke(env, "autopilot", "start", "demo", "--yes", "--goal", "M1", "--foreground") == 1
    assert "blocked:T1" in capsys.readouterr().out
    assert invoke(env, "autopilot", "status", "demo", "--json") == 0
    run, = json.loads(capsys.readouterr().out)
    assert run["status"] == "stopped" and run["stop_reason"] == "blocked:T1"
    explanation = run["explanation"]
    assert "dependencies" in explanation["summary"] and "T1" in explanation["summary"]
    assert explanation["commands"][-1] == {"command": "orch autopilot resume demo --goal M1", "human_only": True}
    assert run["review_commands"] == ["git log --oneline main..dev/m1", "git diff --stat main...dev/m1"]
    assert invoke(env, "autopilot", "status") == 0
    table = capsys.readouterr().out
    assert explanation["summary"] in table and explanation["log"] in table
    assert "[human only] orch autopilot resume demo --goal M1" in table
    assert all(term in table for term in ["demo/M1", "dev/m1", "usage", "budgets", "blocked:T1",
                                          "git diff --stat main...dev/m1"])

    path = env.config.server.data_dir / "autopilot" / "demo" / "m1" / "state.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(status="running", pid=os.getpid(), pid_created=cli.process_created(os.getpid()),
                waiting=dict(reason="quota", until="2099-01-01T00:00:00Z", attempt=1))
    path.write_text(json.dumps(data), encoding="utf-8")
    assert invoke(env, "autopilot", "start", "demo", "--yes", "--goal", "M1") == 2
    assert "already running" in capsys.readouterr().err
    assert invoke(env, "autopilot", "status", "--json") == 0
    running, = json.loads(capsys.readouterr().out)
    assert "explanation" not in running
    assert invoke(env, "autopilot", "status") == 0
    table = capsys.readouterr().out
    assert explanation["summary"] not in table
    assert "waiting for quota until 2099-01-01T00:00:00Z" in table
    assert invoke(env, "autopilot", "stop", "demo") == 0
    assert path.with_name("STOP").is_file()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["status"] == "stopping"
    data.update(status="running", pid=0, waiting=None)
    path.write_text(json.dumps(data), encoding="utf-8")
    capsys.readouterr()
    assert invoke(env, "autopilot", "status", "--json") == 0
    dead, = json.loads(capsys.readouterr().out)
    assert dead["status"] == "dead" and dead["dead"]
    assert "exited unexpectedly" in dead["explanation"]["summary"]
    assert invoke(env, "autopilot", "resume", "demo", "--yes", "--goal", "M1", "--foreground") == 1
    assert autopilot.list_runs(env.config, include_events=True)[0]["events"][-3]["step"] == "baseline"
    assert not path.with_name("STOP").exists()


def test_autopilot_background_arguments(autopilot_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    env = autopilot_env
    make_plan(env)
    spawned = []

    def fake_spawn(args: list[str], **options: Any) -> SimpleNamespace:
        spawned.append(args)
        assert options["stdout"].name.endswith("autopilot.log")
        assert options["stderr"] is options["stdout"]
        assert all(options[k] == v for k, v in cli.background_options().items())
        return SimpleNamespace(pid=os.getpid())

    # Replace only the loop launcher. Git still uses the real subprocess module.
    monkeypatch.setattr(autopilot, "subprocess", SimpleNamespace(Popen=fake_spawn, DEVNULL=-3))
    assert invoke(env, "autopilot", "start", "demo", "--yes", "--goal", "M1") == 0
    assert spawned[0][-3:] == ["_autopilot", "demo", "M1"]
    text = capsys.readouterr().out
    assert f"pid={os.getpid()}" in text and "branch=dev/m1" in text
    assert invoke(env, "_autopilot", "demo", "M1") == 1
    assert autopilot.list_runs(env.config)[0]["stop_reason"] == "blocked:T1"


def test_autopilot_foreground_completed(autopilot_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    s = Scenario(autopilot_env)
    monkeypatch.setattr(cli, "_launch_driver", lambda config, record: s.launch(record))
    monkeypatch.setattr(autopilot.planner, "write_spec", s.planner.write_spec)
    monkeypatch.setattr(autopilot.planner, "review_task", s.planner.review_task)
    monkeypatch.setattr(autopilot.integration, "merge_task", s.integration.merge_task)
    assert invoke(s.env, "autopilot", "start", "demo", "--yes", "--goal", "M1", "--foreground") == 0
    assert "completed" in capsys.readouterr().out
    assert s.launches == ["A"] and s.env.store.load("A").state == State.MERGED


def test_parked_status_and_show(autopilot_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = autopilot_env
    env.config.planner = replace(env.config.planner, executable=sys.executable)
    s = Scenario(env)
    plan(env, {"id": "A"}, {"id": "B"}, {"id": "C"})
    s.states.update(A="audit_violation", B="dependency_change")
    state = s.stopped("parked:A,B")
    for status in ("stopped", "running"):
        state.status = status
        if status == "running":
            state.stop_reason = None
        autopilot._write(s.directory, state)
        assert invoke(env, "autopilot", "status") == 0
        output = capsys.readouterr().out
        assert "Parked: A, B" in output.splitlines()[0]
        assert "orch review A --pass" in output and "orch approve B --dependencies" in output
        assert output.count("orch autopilot resume demo --goal M1") == 1
        assert invoke(env, "autopilot", "status", "--json") == 0
        run, = json.loads(capsys.readouterr().out)
        assert run["status"] == status and run["parked"] == state.parked
        assert list(run["explanation"]["parked"]) == ["A", "B"]
        args = ("autopilot", "show", "demo", "--goal", "M1")
        assert invoke(env, *args) == 0
        output = capsys.readouterr().out
        assert "Parked: A (audit_violation)" in output and "Parked: B (dependency_change)" in output
        assert invoke(env, *args, "--json") == 0
        view = json.loads(capsys.readouterr().out)
        assert view["run"]["parked"] == state.parked and not view["ready"]


def test_show_reused_verification(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    entry = integration.create(env.config, "demo", "M1", by="cli")
    target = Path(entry.worktree)
    git(["commit", "--allow-empty", "-m", "release"], target)
    commit = git(["rev-parse", "HEAD"], target).strip()
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state="merged")
    project = env.config.project("demo")
    args = ("autopilot", "show", "demo", "--goal", "M1")
    with integration._registry(env.config, project) as (path, branches):
        branches[entry.branch].merges.append(dict(
            task=record.id, commit=commit, merge_commit=commit, verified=True, ts=entry.created,
            reused_from=dict(task="A", round=2, ts=entry.created)))
        integration._save(path, branches)
    assert invoke(env, *args) == 0
    output = capsys.readouterr().out
    assert "True (reused from A, round 2)" in output and "Ready: yes" in output
    assert "Warning: the current tip of dev/m1" in output
    second = env.store.create(replace(parse_task(env.spec), id="T2"), "quick")
    second.update(state="merged")
    with integration._registry(env.config, project) as (path, branches):
        branches[entry.branch].merges.append(dict(
            task=second.id, commit=commit, merge_commit=commit, verified=True, ts=entry.created,
            reused_from=None))
        branches[entry.branch].checked = dict(commit=commit, key=integration._key(project, target, commit),
                                              ts=entry.created)
        integration._save(path, branches)
    assert invoke(env, *args) == 0
    output = capsys.readouterr().out
    assert "True (reused from A, round 2)" in output and "Warning:" not in output


def test_accept_warns_on_branch_cleanup_failure(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                                   capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    entry = integration.create(env.config, "demo", "M1", by="cli")
    git(["commit", "--allow-empty", "-m", "release"], Path(entry.worktree))

    def fail_delete(args: list[str], cwd: Path, *, check: bool = True) -> str:
        if args[0] == "update-ref" and "-d" in args:
            raise integration.WorktreeError(f"{entry.branch}: deletion failed")
        return git(args, cwd, check=check)

    monkeypatch.setattr(integration, "git", fail_delete)
    allow_yes(env)
    assert invoke(env, "autopilot", "accept", "demo", "--goal", "M1", "--yes") == 0
    output = capsys.readouterr()
    assert "Merged " in output.out and f"Warning: {entry.branch}: deletion failed" in output.err
    assert git(["branch", "--list", entry.branch], env.config.project("demo").repo)


def test_milestone_show_and_accept(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    entry = integration.create(env.config, "demo", "M1", by="cli")
    git(["commit", "--allow-empty", "-m", "release"], Path(entry.worktree))
    args = ("demo", "--goal", "M1")
    record = env.store.create(replace(parse_task(env.spec), source=None, milestone="M1"), "quick")
    record.update(state="merged")
    record.events.append("review", verdict="pass", open_issues=[{"for": "Later", "text": "Check parser."}])
    assert invoke(env, "autopilot", "show", *args, "--json") == 0
    view = json.loads(capsys.readouterr().out)
    assert view["open_issue_count"] == 1 and view["open_issues"][0]["delivery"] == "goes to Later"
    assert view["branch"] == entry.branch and view["ready"]
    assert view["commits"][0]["subject"] == "release"
    repo = env.config.project("demo").repo
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert invoke(env, "autopilot", "accept", *args) == 2
    captured = capsys.readouterr()
    assert "release" in captured.out and "--yes" in captured.err
    assert "Open issues: 1" in captured.out and "Check parser." in captured.out
    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "m1")
    assert invoke(env, "autopilot", "accept", *args) == 2
    assert "not accepted" in capsys.readouterr().err
    assert git(["rev-parse", "main"], repo).strip() == entry.base_commit
    allow_yes(env)
    assert invoke(env, "autopilot", "accept", *args, "--yes") == 0
    output = capsys.readouterr().out
    assert git(["rev-parse", "main"], repo).strip() in output and str(repo) in output
    assert f"Deleted branch {entry.branch}" in output and not git(["branch", "--list", entry.branch], repo)
    assert integration.get(env.config, "demo", entry.branch).accepted["by"] == "cli"
    assert invoke(env, "autopilot", "show", *args, "--json") == 0
    accepted = json.loads(capsys.readouterr().out)
    assert accepted["accepted"]["by"] == "cli" and accepted["commits"] == view["commits"]


@pytest.mark.parametrize("job", ["spec", "review"])
def test_planner_cli_prints_kind_and_reset(planner_env: PipelineEnv, job: str,
                                           capsys: pytest.CaptureFixture[str]) -> None:
    env = planner_env
    make_plan(env)
    raw = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    raw["planner"]["env"].update(FAKE_CLAUDE_MODE="error", FAKE_CLAUDE_ERROR="429 resets at 2099-01-01T00:00:00Z")
    env.config.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    args = ["demo", "T2"] if job == "spec" else [env.run().id]
    assert invoke(env, "planner", job, *args) == 2
    error = capsys.readouterr().err
    assert "kind=quota" in error and "reset_at=2099-01-01T00:00:00+00:00" in error
    assert len(history(env)) == 1


def test_show_manual_merge(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    entry = integration.create(env.config, "demo", "M1", by="cli")
    target = Path(entry.worktree)
    git(["commit", "--allow-empty", "-m", "release"], target)
    commit = git(["rev-parse", "HEAD"], target).strip()
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state="merged", base_branch=entry.branch, commit=commit, merge_commit=commit, merged_via="manual")
    record.events.append("merge", by="planner", method="manual")
    assert invoke(env, "autopilot", "show", "demo", "--goal", "M1") == 0
    output = capsys.readouterr().out
    assert "False" in output and "manual\tplanner" in output and "Warning:" in output


def test_issues_filter_close_and_unreadable_task(pipeline_env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    plan(env, {"id": "A"})
    for name in ("A", "B", "Broken"):
        record = env.store.create(replace(parse_task(env.spec), id=name, source=None, milestone="M2"), "quick")
        record.update(state="merged")
        record.events.append("review", verdict="pass", open_issues=[{"for": "C", "text": "Check parser."}])
        if name == "Broken":
            (record.dir / "meta.json").write_text("{", encoding="utf-8")
    assert invoke(env, "issues", "demo", "--milestone", "M1", "--json") == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == [dict(id="A#1", target="C", status="open", text="Check parser.")]
    assert "Broken" in output.err and "may be shown as open" in output.err
    assert invoke(env, "issues", "close", "A#2", "--reason", "Fixed") == 2
    assert invoke(env, "issues", "close", "A#1", "--reason", " ") == 2
    assert invoke(env, "issues", "close", "A#1", "--reason", "Fixed", "--by", "person") == 0
    capsys.readouterr()
    assert invoke(env, "issues", "close", "A#1", "--reason", "Again") == 0
    assert "already closed by person" in capsys.readouterr().out
    event, = env.store.load("A").events.read({"issue"})
    assert event["task"] == "A" and event["reason"] == "Fixed"
    assert invoke(env, "issues", "demo", "--json") == 0
    assert [row["id"] for row in json.loads(capsys.readouterr().out)] == ["B#1"]
    assert invoke(env, "issues", "demo", "--all", "--json", "--milestone", "M1") == 0
    row, = json.loads(capsys.readouterr().out)
    assert row == dict(id="A#1", target="C", status="closed", text="Check parser.",
                       closed_by="person", reason="Fixed", handled_by=None)
    assert invoke(env, "issues", "demo", "--milestone", "M2") == 0
    assert "B#1" in capsys.readouterr().out


def test_close_issue_reports_unreadable_source_log(pipeline_env: PipelineEnv,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state="merged")
    record.events.append("review", verdict="pass", open_issues=[{"text": "Check parser."}])
    with patch.object(cli.EventLog, "read", side_effect=OSError("Cannot read source log")):
        assert invoke(env, "issues", "close", f"{record.id}#1", "--reason", "Fixed") == 2
    error = capsys.readouterr().err
    assert "Unknown issue" in error and "Cannot read source log" in error
    assert not record.events.read({"issue"})


def test_guide_without_config(pipeline_env: PipelineEnv, isolated: Path, monkeypatch: pytest.MonkeyPatch,
                              capsys: pytest.CaptureFixture[str]) -> None:
    with patch.object(cli.agent_setup, "refresh_skills") as refresh:
        outside = isolated / "toy"
        outside.mkdir()
        monkeypatch.chdir(outside)
        assert main(["guide", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["state"] == "no_git"
        monkeypatch.chdir(pipeline_env.config.project("demo").repo)
        assert main(["guide"]) == 0
        text = capsys.readouterr().out
        assert "not registered" in text and "orch init" in text
        assert main(["guide", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == {"state": "not_registered", "text": text.strip()}
        refresh.assert_not_called()
    assert not cli.home.home_config_path().exists()


def test_guide_worktrees(pipeline_env: PipelineEnv, isolated: Path, monkeypatch: pytest.MonkeyPatch,
                         capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    repo = env.config.project("demo").repo
    sub = repo / "src"
    sub.mkdir()
    worktree = isolated / "worktrees/T1"
    git(["worktree", "add", "-b", "orch/T1", str(worktree), "main"], repo)
    monkeypatch.setenv("ORCH_HOME", str(env.root))
    before = env.config.path.read_bytes()
    with patch.object(cli, "run_doctor") as doctor:
        for directory in (repo, sub, worktree):
            monkeypatch.chdir(directory)
            assert main(["guide"]) == 0
            text = capsys.readouterr().out
            assert "orch propose FILE" in text
            assert main(["guide", "--json"]) == 0
            page = json.loads(capsys.readouterr().out)
            assert page["state"] == "needs_proposal" and page["project"] == "demo"
            assert page["base_branch"] == "main" and page["text"] == text.strip()
        doctor.assert_not_called()
    assert env.config.path.read_bytes() == before
    assert git(["status", "--porcelain"], repo) == git(["status", "--porcelain"], worktree) == ""


def test_short_commands(pipeline_env: PipelineEnv, isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    project.plan_path.parent.mkdir()
    project.plan_path.write_text("project: demo\nmilestones: []\ntasks: []\n", encoding="utf-8")
    sub = project.repo / "src"
    sub.mkdir()
    worktree = isolated / "worktrees/T1"
    git(["worktree", "add", "-b", "orch/T1", str(worktree), "main"], project.repo)
    monkeypatch.setenv("ORCH_HOME", str(env.root))
    for directory in (project.repo, sub, worktree):
        monkeypatch.chdir(directory)
        (directory / "orch.yaml").write_text("version: 999\n", encoding="utf-8")
        for command in (["progress"], ["gantt", "--format", "json"], ["handoff"], ["issues"], ["rejections"]):
            assert main(command) == 0
        with patch.object(cli, "run_doctor", return_value=cli.DoctorReport("demo", "", "", "", None, [], {}, [])) as doctor:
            assert invoke(env, "doctor", "--no-build") == 0
            assert doctor.call_args.args[1] == "demo"
        for action in ("start", "resume", "show", "accept", "stop", "status"):
            goal = [] if action in ("stop", "status") else ["--goal", "M1"]
            with patch.object(cli, "_autopilot_command", return_value=0) as run:
                assert invoke(env, "autopilot", action, *goal) == 0
                assert run.call_args.args[2].project == "demo"


def test_project_inference_errors(pipeline_env: PipelineEnv, isolated: Path, monkeypatch: pytest.MonkeyPatch,
                                  capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    data = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    data["projects"]["cpp-app"] = data["projects"]["demo"].copy()
    env.config.path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert invoke(env, "progress") == 2
    error = capsys.readouterr().err
    assert "No project" in error and "demo" in error and "cpp-app" in error
    elsewhere = dict(project="toy", status="completed", dead=False, branch="dev/m1")
    with patch.object(autopilot, "list_runs", return_value=[elsewhere]) as runs:
        assert invoke(env, "autopilot", "status", "--json") == 0
        assert runs.call_args.args[1] is None
        assert json.loads(capsys.readouterr().out) == [elsewhere]
    monkeypatch.chdir(env.config.project("demo").repo)
    for args in (["progress"], ["autopilot", "status"]):
        assert invoke(env, *args) == 2
        error = capsys.readouterr().err
        assert "Multiple" in error and "demo" in error and "cpp-app" in error
    assert invoke(env, "issues", "demo") == 0
    for args in (["planner", "spec", "T1"], ["_autopilot", "M1"]):
        with pytest.raises(SystemExit):
            invoke(env, *args)


def test_overview(pipeline_env: PipelineEnv, isolated: Path, monkeypatch: pytest.MonkeyPatch,
                  capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "Configured projects" in out and "demo" in out and "usage:" not in out
    monkeypatch.chdir(env.config.project("demo").repo)
    assert main([]) == 0
    assert "orch init" in capsys.readouterr().out
    assert not cli.home.home_config_path().exists()
    record = env.store.create(parse_task(env.spec), "quick")
    record.update(state="awaiting_human")
    with patch.object(autopilot, "list_runs", return_value=[dict(milestone="M1", status="running", dead=False)]):
        assert invoke(env) == 0
    out = capsys.readouterr().out
    assert all(term in out for term in ("demo", "M1", "T1", "awaiting_human", "orch progress"))
    assert 1 <= out.count("orch ") <= 3


@pytest.mark.parametrize("core_only", [True, False])
def test_first_project_add(pipeline_env: PipelineEnv, isolated: Path, monkeypatch: pytest.MonkeyPatch,
                           capsys: pytest.CaptureFixture[str], core_only: bool) -> None:
    if core_only:
        monkeypatch.setitem(sys.modules, "ruamel.yaml", None)
    repo = pipeline_env.config.project("demo").repo
    monkeypatch.chdir(repo)
    stdin = StringIO("yes\n")
    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)
    monkeypatch.setattr(sys, "stdin", stdin)
    assert main(["project", "add", "demo", "--repo", "."]) == 0
    path = isolated / "home/orch.yaml"
    entry = yaml.safe_load(path.read_text(encoding="utf-8"))["projects"]["demo"]
    assert entry["planning_dir"] == "projects/demo"
    assert entry["standing_rules"] == "projects/demo/rules/demo.md"
    project = cli.load_config(path).project("demo")
    assert project.standing_rules is not None and project.standing_rules.is_file()
    assert (project.planning_dir / "approved.json").is_file()
    preview = capsys.readouterr().out
    for location in (project.tasks_dir, project.notes_dir, project.plan_path, project.standing_rules):
        assert str(location) in preview and location.exists()
    assert not (repo / "orch.yaml").exists()
    assert main(["progress"]) == 0
    assert "Next:" in capsys.readouterr().out
    (repo / "orch.yaml").write_text("version: 999\n", encoding="utf-8")
    assert main(["progress", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["project"] == "demo" and "Ignoring" in captured.err


def test_worker_defaults_in_history(pipeline_env: PipelineEnv, isolated: Path, monkeypatch: pytest.MonkeyPatch,
                                    capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    data = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    data["codex"].update(common_args=[], sandbox_preflight=False)
    data["profiles"]["quick"] = {}
    data["roles"] = {"reviewer": {"profile": "quick"}}
    env.config.path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert invoke(env, "run", str(env.spec)) == 0
    record = env.store.load("T1")
    turn, = record.events.read({"agent_turn"})
    assert turn["model"] == turn["effort"] == "default"
    assert turn["session"] and turn["tokens_in"] > 0
    assert invoke(env, "report", record.id) == 0
    assert "default / default" in capsys.readouterr().out
    assert invoke(env, "stats") == 0
    assert "default / default" in capsys.readouterr().out
    assert invoke(env, "stats", "--json") == 0
    assert json.loads(capsys.readouterr().out)["total"]["model_settings"] == [["default", "default"]]
    monkeypatch.setenv("FAKE_CODEX_MODE", "review-pass")
    assert invoke(env, "planner", "review", record.id) == 0
    review, = record.events.read({"planner"})
    assert review["model"] == "default" and review["same_model"] is False
    for request in env.history():
        assert request["argv"].count("--json") == 1 and "-m" not in request["argv"]


def test_setup_confirmation(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                            capsys: pytest.CaptureFixture[str]) -> None:
    from orch.doctor import Check

    env = pipeline_env
    monkeypatch.setenv("ORCH_HOME", str(env.root))
    monkeypatch.chdir(env.config.project("demo").repo)
    file = env.root / "demo.yaml"
    file.write_text("""prepare:
  - {cmd: demo-missing-program, source: 'guess: README'}
checks:
  - {name: types, cmd: demo, source: scripts}
decisions:
  - {question: 'Run every round?', answer: 'Only on request.'}
""", encoding="utf-8")
    assert invoke(env, "propose", str(file)) == 0
    assert "no inputs" in capsys.readouterr().out
    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: False)
    assert invoke(env, "approve", "--setup", "--yes") == 2
    assert invoke(env, "approve", "--setup") == 2
    assert not (env.root / "approved.json").exists()
    assert "console" in capsys.readouterr().err
    monkeypatch.setattr(cli.confirm, "_is_console", lambda stream: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "demo")
    failed = cli.DoctorReport("demo", "", "", "", None, [Check("types", "fail", "demo failed")], {}, [])
    with patch.object(cli, "run_doctor", return_value=failed):
        assert invoke(env, "approve", "--setup", "demo") == 1
    output = capsys.readouterr().out
    for text in ("GUESS", "README", "scripts", "Run every round?", "Only on request.", "outside the sandbox",
                 "Warning", "no inputs", "program not found", "demo failed"):
        assert text in output
    assert (env.root / "approved.json").is_file() and not (env.root / "proposal.yaml").exists()
