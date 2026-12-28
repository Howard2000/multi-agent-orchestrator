from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import psutil
import pytest
import yaml

from orch import cli, ops, packs, pipeline, planner, prepare, recovery, verified
from orch.config import BuildSpec, CheckSpec, Config, ConfigError, PrepareSpec, TestSpec as CommandTest, load_config
from orch.pipeline import RunOptions, build_report, run_task
from orch.proc import ProcResult, kill_tree
from orch.quota import block_worker, clear_worker, worker_block
from orch.runner import CheckResult
from orch.states import State
from orch.store import StoreError, TaskRecord, TaskStore
from orch.taskspec import TaskSpecError, parse_task
from orch.worktree import WorktreeError, commit_tree, git, open_worktree
from orch.workers import WorkerTurn
from orch.config import ClaudeCodeConfig


@dataclass
class PipelineEnv:
    root: Path
    config: Config
    spec: Path
    store: TaskStore
    command: str

    def run(self, opts: RunOptions | None = None) -> TaskRecord:
        return run_task(self.config, self.spec, self.store, opts or RunOptions())

    def history(self) -> list[dict]:
        return [json.loads(line) for line in
                (self.root / "history.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def pipeline_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PipelineEnv:
    # Keep Git settings and all child artifacts independent of the user's home.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("FAKE_CODEX_SEQUENCE", "FAKE_CODEX_COUNTER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FAKE_CODEX_MODE", "fixed")
    monkeypatch.setenv("FAKE_CODEX_LOG", str(tmp_path / "received.json"))
    monkeypatch.setenv("FAKE_CODEX_HISTORY", str(tmp_path / "history.jsonl"))
    repo = tmp_path / "repo"
    repo.mkdir()
    git(["-c", "init.defaultBranch=main", "init"], repo)
    git(["config", "user.name", "Pipeline Test"], repo)
    git(["config", "user.email", "pipeline@example.invalid"], repo)
    git(["config", "core.autocrlf", "false"], repo)
    for name in ("answer.txt", "protected.txt"):
        (repo / name).write_text("original\n", encoding="utf-8")
    git(["add", "."], repo)
    git(["commit", "-m", "base"], repo)
    script = Path(__file__).with_name("fake_codex.py").resolve()
    if os.name == "nt":
        wrapper = tmp_path / "fake.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        wrapper = tmp_path / "fake-codex"
        wrapper.write_text(f"#!{sys.executable}\n" + script.read_text(encoding="utf-8"), encoding="utf-8")
        wrapper.chmod(0o755)
    validator = tmp_path / "validate.py"
    validator.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "ok = Path('answer.txt').read_text(encoding='utf-8').strip() == 'fixed'\n"
        "if not ok: print('answer.txt(3,2): error C1234: expected fixed')\n"
        "print('answer.txt(1): warning C4321: sample warning')\n"
        "sys.exit(0 if ok else 1)\n", encoding="utf-8",
    )
    command = '{python} "' + str(validator) + '"'
    config_path = tmp_path / "orch.yaml"
    config_path.write_text(yaml.safe_dump({
        "version": 1, "server": {"data_dir": str(tmp_path / "data")},
        "codex": {"wrapper": str(wrapper), "common_args": ["--json"]},
        "profiles": {"quick": {"model": "fake-quick", "effort": "low"},
                     "deep": {"model": "fake-deep", "effort": "high"}},
        "routing": {"default": "quick", "escalate": {
            "after_fix_rounds": 2, "ladder": ["quick", "deep"]}},
        "projects": {"demo": {"repo": str(repo), "base_branch": "main",
                               "worktree_root": str(tmp_path / "worktrees"),
                               "forbidden_paths": ["protected.txt"]}},
    }), encoding="utf-8")
    spec = tmp_path / "task.md"
    spec.write_text("---\nid: T1\nproject: demo\ntitle: 修复 answer\n"
                    "files_hint: [answer.txt]\nacceptance: [Works]\n---\n修改内容。\n",
                    encoding="utf-8")
    config = load_config(config_path)
    return PipelineEnv(tmp_path, config, spec, TaskStore(config.server.data_dir), command)


def sequence(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch, modes: str) -> None:
    monkeypatch.setenv("FAKE_CODEX_SEQUENCE", modes)
    monkeypatch.setenv("FAKE_CODEX_COUNTER", str(env.root / "counter"))


def transitions(record: TaskRecord) -> list[str]:
    return [event["to"] for event in record.events.read({"state"})]


def set_acceptance(env: PipelineEnv, items: list) -> None:
    text = env.spec.read_text(encoding="utf-8")
    env.spec.write_text(text.replace("[Works]", json.dumps(items)), encoding="utf-8")


def test_foreground_waits_for_submission(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                         capsys: pytest.CaptureFixture[str]) -> None:
    env = pipeline_env
    other = env.root / "other.md"
    other.write_text(env.spec.read_text(encoding="utf-8").replace("id: T1", "id: T2"), encoding="utf-8")
    env.config.limits.max_parallel_workers = 0
    staged = threading.Event()
    contended = threading.Event()
    transition = TaskRecord.transition
    remove_stale = pipeline.SchedulerLock._remove_stale

    def queue(record: TaskRecord, dst: State, **fields: Any) -> None:
        transition(record, dst, **fields)
        if record.id == "T2" and dst == State.QUEUED:
            staged.set()
            assert contended.wait(5)
            assert env.store.list() == []

    def wait_for_lock(lock: pipeline.SchedulerLock) -> None:
        contended.set()
        remove_stale(lock)

    monkeypatch.setattr(TaskRecord, "transition", queue)
    monkeypatch.setattr(pipeline.SchedulerLock, "_remove_stale", wait_for_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(ops.submit, env.config, env.store, other, by="cli", launch=lambda _: 0)
        assert staged.wait(5)
        record = run_task(env.config, env.spec, cli._ConsoleStore(env.config.server.data_dir))
        assert pending.result().id == "T2"
    output = capsys.readouterr().out
    assert "T1: draft -> queued" in output and "T1: coding -> awaiting_review" in output
    assert record.state == State.AWAITING_REVIEW
    assert not record.events.read({"human"})
    assert env.store.load("T2").state == State.QUEUED


def test_happy_path(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    rules = env.root / "rules.md"
    rules.write_text("\ufeffKeep the public API.", encoding="utf-8")
    env.config.project("demo").standing_rules = rules
    record = env.run()
    assert record.state == State.AWAITING_REVIEW
    assert not (env.config.server.data_dir / "verified").exists()
    assert transitions(record) == ["draft", "queued", "preparing", "coding", "awaiting_review"]
    meta = env.store.load("T1").meta
    assert meta == record.meta
    assert meta["round"] == 1 and meta["pid"] is None
    assert meta["branch"] == "orch/T1" and meta["base_commit"]
    assert meta["session"] and meta["tokens_billable"] == 103
    assert (Path(meta["worktree"]) / "answer.txt").read_text(encoding="utf-8") == "fixed\n"
    assert (env.config.project("demo").repo / "answer.txt").read_text(encoding="utf-8") == "original\n"
    assert "Keep the public API." in env.history()[0]["stdin"]
    turn = record.events.read({"agent_turn"})[0]
    assert (turn["tokens_in"], turn["tokens_cached_in"], turn["tokens_out"],
            turn["tokens_reasoning_out"]) == (101, 11, 13, 3)
    assert turn["profile"] == "quick" and turn["ok"] and turn["exit"] == 0
    assert turn["worker"] == "codex" and turn["cost_usd"] is None
    assert {event["kind"] for event in record.events.read({"agent_event"})} == {"command", "file_change"}
    preflight, audit = record.events.read({"audit"})
    assert preflight["check"] == "sandbox_preflight" and preflight["ok"]
    assert audit["changed"] == ["answer.txt"]
    report = (record.dir / "report.md").read_text(encoding="utf-8")
    assert report == build_report(env.store.load("T1"))
    for text in ("修复 answer", "awaiting_review", "- Worker turn (codex): fake-quick", "Round 1", "answer.txt",
                 "Diff --stat", "no violations", "## Final worker message"):
        assert text in report
    assert record.round_path(1, "final.md").read_text(encoding="utf-8") in report


def test_report_for_mixed_checks(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    record = pipeline.start_task(env.config, env.spec, env.store)
    with record.events.path.open("a", encoding="utf-8") as stream:
        stream.write(
            '{"type":"build","round":1,"ok":false,"exit":1,"timed_out":false,'
            '"errors":[{"code":"C1"}],"error_count":1}\n'
            '{"type":"test","round":1,"name":"unit","ok":true,"exit":0,"timed_out":false,'
            '"crashed":false,"forbidden_hits":[]}\n'
            '{"type":"check","round":2,"name":"smoke","ok":false,"exit":2,"timed_out":true,'
            '"aborted":false,"duration_s":5,"crashed":true,"forbidden_hits":["panic"],'
            '"issues":[],"error_count":0,"warning_count":0,"new_warnings":[],"log_path":"smoke.log"}\n'
            '{"type":"check","round":2,"name":"lint","ok":true}\n'
        )
    assert [line for line in build_report(record).splitlines() if line.startswith("- Check ")] == [
        "- Check build: ok=False; exit=1; timed_out=False; errors=1",
        "- Check unit: ok=True; exit=0; timed_out=False; crashed=False; forbidden_hits=[]",
        "- Check smoke: ok=False; exit=2; timed_out=True; errors=0; crashed=True; forbidden_hits=['panic']",
        "- Check lint: ok=True; exit=None; timed_out=None",
    ]


def test_report_with_unreadable_spec(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    record = pipeline.start_task(env.config, env.spec, env.store)
    record.events.append("check", round=1, name="unit", ok=True)
    (record.dir / "task.md").write_text("invalid", encoding="utf-8")
    assert "- Check unit: ok=True" in build_report(record)


def test_report_for_turn_without_worker(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    record = pipeline.start_task(env.config, env.spec, env.store)
    with record.events.path.open("a", encoding="utf-8") as stream:
        stream.write('{"type":"codex","round":1,"session":"demo","model":"legacy","effort":"low","ok":true,'
                     '"tokens_in":11,"tokens_cached_in":1,"tokens_out":3,"tokens_reasoning_out":2,'
                     '"duration_s":1.5}\n')
    record.events.append("agent_turn", round=2, session="demo", worker="codex", model="legacy",
                         effort="low", ok=True, tokens_in=16, tokens_cached_in=3, tokens_out=6,
                         tokens_reasoning_out=3, duration_s=1)
    record.update(tokens_billable=32)
    report = build_report(record)
    assert ("- Worker turn: legacy / low; ok=True; tokens in=11, cached=1, out=3, reasoning=2; duration=1.50s"
            in report.splitlines())
    assert "tokens in=5, cached=2, out=3, reasoning=1" in report
    assert "Billable tokens: 32 " in report


@pytest.mark.parametrize(("exit_code", "timed_out", "enabled", "sandbox", "hint"), [
    (0, False, True, "workspace-write", None),
    (1, False, True, "workspace-write", None),
    (0, True, True, "workspace-write", "Fix this worker"),
    (1, False, False, "workspace-write", None),
    (1, False, True, "danger-full-access", None),
])
def test_sandbox_preflight(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                           exit_code: int, timed_out: bool, enabled: bool,
                           sandbox: str, hint: str | None) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    project.sandbox = sandbox
    env.config.codex.sandbox_preflight = enabled
    probe = env.root / ("custom.cmd" if os.name == "nt" else "custom")
    probe.touch(mode=0o755)
    env.config.codex.env.update(PATH=str(env.root), PATHEXT=".CMD")
    env.config.codex.sandbox_preflight_cmd = ["custom", "probe"]
    env.config.codex.sandbox_repair_hint = hint
    calls: list[str] = []
    log_lines = [f"probe line {index}" for index in range(25)]

    def sandbox_exec(args: list[str], **kwargs: Any) -> ProcResult:
        calls.append("preflight")
        assert args == [str(probe), "probe"]
        assert kwargs["cwd"] == project.worktree_root / "T1"
        assert kwargs["sandbox"] == sandbox and kwargs["timeout_s"] == 60
        assert Path(kwargs["env"]["TEMP"]).parent == kwargs["cwd"]
        assert kwargs["log_path"].name == "r1.sandbox-preflight.txt"
        kwargs["log_path"].write_text("\n".join(log_lines), encoding="utf-8")
        return ProcResult(exit_code, timed_out, False, 0.5)

    def turn(profile: Any, prompt: str, **kwargs: Any) -> WorkerTurn:
        calls.append("turn")
        return WorkerTurn("session", 0, "", 1, 0, 0, 0, 0.1, False, False, [], True)

    worker = SimpleNamespace(name="codex", run_turn=turn, supports_sandbox_exec=lambda: True,
                             sandbox_exec=sandbox_exec)
    monkeypatch.setattr(pipeline, "get_worker", lambda config, profile: worker)
    record = env.run()
    events = [event for event in record.events.read({"audit"})
              if event.get("check") == "sandbox_preflight"]
    if not enabled or sandbox == "danger-full-access":
        assert not events and calls == ["turn"]
        assert record.state == State.AWAITING_REVIEW
        return
    preflight, = events
    ok = exit_code == 0 and not timed_out
    assert (preflight["round"], preflight["ok"], preflight["duration_s"]) == (1, ok, 0.5)
    if ok:
        assert record.state == State.AWAITING_REVIEW and calls == ["preflight", "turn"]
    else:
        assert record.state == State.FAILED and calls == ["preflight"]
        assert record.events.tail(1)[0]["reason"] == "sandbox_unavailable"
        error, = record.events.read({"error"})
        assert error["reason"] == "sandbox_unavailable"
        assert error["message"].splitlines() == log_lines[-20:]
        assert (error["hint"] == hint if hint is not None else
                "orch doctor <project>" in error["hint"] and "orch reopen <task>" in error["hint"])
        assert error["hint"] in (record.dir / "report.md").read_text(encoding="utf-8")
        assert not record.meta["session"] and record.meta["tokens_billable"] == 0
        assert not record.events.read({"agent_turn"})


def test_sandbox_error_during_turn(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    monkeypatch.setenv("FAKE_CODEX_MODE", "sandbox_error")
    env.config.codex.sandbox_repair_hint = "Repair this worker"
    record = env.run()
    assert record.state == State.FAILED and len(env.history()) == 1
    turn, error, failed = record.events.tail(3)
    assert turn["type"] == "agent_turn" and turn["sandbox_broken"]
    assert error["reason"] == failed["reason"] == "sandbox_unavailable"
    assert error["message"] == "Setup helper exited with status 1"
    assert error["hint"] == "Repair this worker"


@pytest.mark.parametrize("parsed_errors", [True, False])
def test_build_fix_resume(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                          parsed_errors: bool) -> None:
    env = pipeline_env
    env.config.project("demo").build = BuildSpec(env.command, error_parser="msbuild" if parsed_errors else "none")
    sequence(env, monkeypatch, "broken,fixed")
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.round == 2
    assert transitions(record) == ["draft", "queued", "preparing", "coding", "checking",
                                   "fixing", "checking", "awaiting_review"]
    history = env.history()
    assert "answer.txt(3,2): error C1234: expected fixed" in history[1]["stdin"]
    assert "build check failed in round 1" in history[1]["stdin"]
    turns = record.events.read({"agent_turn"})
    assert turns[0]["session"] == turns[1]["session"] == history[1]["argv"][-2]
    assert history[1]["argv"][:2] == ["exec", "resume"]
    builds = record.events.read({"check"})
    assert [(build["name"], build["ok"]) for build in builds] == [("build", False), ("build", True)]
    assert builds[0]["error_count"] == int(parsed_errors)
    assert builds[1]["warning_count"] == int(parsed_errors)
    if parsed_errors:
        assert builds[0]["issues"][0]["code"] == "C1234"
        assert builds[1]["new_warnings"][0]["code"] == "C4321"
    assert record.meta["tokens_billable"] == 206


@pytest.mark.parametrize("requested", [False, True])
def test_requested_check_selection(pipeline_env: PipelineEnv, requested: bool) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    project.validation = "agent+verify"
    project.checks = [
        CheckSpec("lint", env.command),
        CheckSpec("balance", env.command, run="requested", exclusive=True),
        CheckSpec("unit", env.command),
        CheckSpec("long", env.command, run="requested"),
    ]
    set_acceptance(env, ["check: unit", {"check": "balance"}, "check: balance"] if requested else ["check: lint"])
    record = env.run()
    expected = ["lint", "balance", "unit"] if requested else ["lint", "unit"]
    assert record.state == State.AWAITING_REVIEW
    assert [event["name"] for event in record.events.read({"check"})] == expected
    prompt = env.history()[0]["stdin"]
    assert ("must not run concurrently" in prompt) == requested
    assert ("balance (from " in prompt) == requested and "long (from " not in prompt
    positions = [prompt.index(f"{name} (from ") for name in expected]
    assert positions == sorted(positions)


def unstable_command(env: PipelineEnv, failures: int) -> str:
    script = env.root / "unstable.py"
    script.write_text(
        "from pathlib import Path\n"
        "counter = Path(__file__).with_suffix('.count')\n"
        "n = int(counter.read_text(encoding='utf-8')) + 1 if counter.exists() else 1\n"
        "counter.write_text(str(n), encoding='utf-8')\n"
        f"if n <= {failures}:\n"
        "    for i in range(1, 7):\n"
        "        print(f'answer.txt({i},2): error C1234: failure number {n}')\n"
        "    raise SystemExit(n)\n", encoding="utf-8",
    )
    return f'{{python}} "{script}"'


def test_flaky_pass_keeps_lock_and_worker_turn(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from orch.locks import test_lock_path

    env = pipeline_env
    project = env.config.project("demo")
    project.checks = [CheckSpec("unit", unstable_command(env, 1), parser="tsc", exclusive=True, retry=1)]
    set_acceptance(env, ["check: unit"])
    lock = test_lock_path(env.config.server.data_dir, project.name)
    original = pipeline.run_check
    locked = []

    def run_check(check: CheckSpec, worktree: Path, log_path: Path, **kwargs: Any) -> CheckResult:
        locked.append(lock.exists())
        return original(check, worktree, log_path, **kwargs)

    monkeypatch.setattr(pipeline, "run_check", run_check)
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and len(env.history()) == record.round == 1
    assert locked == [True, True] and not lock.exists() and len(record.events.read({"lock"})) == 1
    event, = record.events.read({"check"})
    assert event["ok"] and event["flaky"] and event["attempts"] == 2 and event["issues"] == []
    first = event["first_failure"]
    assert first["exit"] == 1 and len(first["issues"]) == 5
    assert Path(first["log_path"]).name == "r1.check.01.unit.log"
    assert Path(event["log_path"]) == Path(first["log_path"]).with_suffix(".retry.log")
    assert Path(first["log_path"]).exists() and Path(event["log_path"]).exists()
    report = build_report(record)
    assert "Check unit: passed (flaky)" in report and "Acceptance check unit: passed (flaky)" in report


def test_failed_twice_uses_second_feedback(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    env.config.project("demo").checks = [CheckSpec("unit", unstable_command(env, 2), parser="tsc", retry=1)]
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.round == 2
    failed, passed = record.events.read({"check"})
    assert failed["attempts"] == 2 and not failed["ok"] and "flaky" not in failed
    assert failed["exit"] == 2 and failed["first_failure"]["exit"] == 1
    assert passed["ok"] and "attempts" not in passed and "first_failure" not in passed
    feedback = env.history()[1]["stdin"]
    assert "failed twice" in feedback and "failure number 2" in feedback and "failure number 1" not in feedback


@pytest.mark.parametrize("reason", ["timeout", "abort", "disabled", "cancelled", "expired"])
def test_no_check_retry(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    env = pipeline_env
    env.config.project("demo").checks = [CheckSpec("unit", env.command, retry=0 if reason == "disabled" else 1)]
    env.config.limits.max_fix_rounds = 0
    calls = []

    def fail(check: CheckSpec, worktree: Path, log_path: Path, **kwargs: Any) -> CheckResult:
        calls.append(log_path)
        if reason == "cancelled":
            kwargs["abort"].set()
        if reason == "expired":
            env.config.limits.task_timeout_min = 0
        log_path.write_text("failure", encoding="utf-8")
        return CheckResult(check.name, False, 1, reason == "timeout", reason == "abort", 1, False,
                           [], [], [], [], False, log_path)

    monkeypatch.setattr(pipeline, "run_check", fail)
    record = env.run()
    event, = record.events.read({"check"})
    assert len(calls) == 1 and "attempts" not in event and "first_failure" not in event
    assert record.state == (State.ABANDONED if reason in ("abort", "cancelled") else State.FAILED)


def test_ordered_checks_retry(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    project.validation = "agent+verify"
    project.checks = [
        CheckSpec("types", '{python} -c "print(123)"'),
        CheckSpec("lint", env.command, parser="tsc"),
        CheckSpec("unit", env.command, exclusive=True),
    ]
    set_acceptance(env, ["check: unit", {"check": "lint"}, "check: the page loads", "test: pytest",
                         {"check": "nope", "other": True}, {"check": "the page loads"}])
    sequence(env, monkeypatch, "broken,fixed")
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.round == 2
    assert transitions(record)[-4:] == ["checking", "fixing", "checking", "awaiting_review"]
    checks = record.events.read({"check"})
    assert [(e["round"], e["name"], e["ok"]) for e in checks] == [
        (1, "types", True), (1, "lint", False), (2, "types", True), (2, "lint", True), (2, "unit", True),
    ]
    assert [Path(e["log_path"]).name for e in checks] == [
        "r1.check.01.types.log", "r1.check.02.lint.log",
        "r2.check.01.types.log", "r2.check.02.lint.log", "r2.check.03.unit.log",
    ]
    assert not (record.dir / "rounds" / "r1.check.03.unit.log").exists()
    assert checks[1]["issues"][0]["code"] == "C1234"
    assert checks[1]["error_count"] == checks[1]["warning_count"] == 1
    assert checks[1]["crashed"] and not checks[1]["aborted"] and checks[1]["forbidden_hits"] == []
    initial, fix = [call["stdin"] for call in env.history()]
    assert initial.index("types (from ") < initial.index("lint (from ") < initial.index("unit (from ")
    assert "must not run concurrently" in initial and "must not run concurrently" in fix
    assert "The lint check failed in round 1." in fix
    assert "answer.txt(3,2): error C1234: expected fixed" in fix
    assert "sample warning" not in fix and "exit=1" not in fix
    assert "check: the page loads" in initial and "test: pytest" in initial
    assert [line for line in build_report(record).splitlines() if line.startswith("- Acceptance check")] == [
        "- Acceptance check unit: passed", "- Acceptance check lint: passed",
    ]


@pytest.mark.parametrize("item", ["check: nope", {"check": "nope"}])
def test_unknown_acceptance_check(pipeline_env: PipelineEnv, item: object) -> None:
    env = pipeline_env
    env.config.project("demo").checks = [CheckSpec("lint", env.command), CheckSpec("unit", env.command)]
    set_acceptance(env, [item])
    with pytest.raises(TaskSpecError, match="nope.*lint, unit"):
        pipeline.start_task(env.config, env.spec, env.store)
    assert not (env.store.tasks_dir / "T1").exists()


@pytest.mark.parametrize("warnings", [True, False])
def test_check_feedback_without_errors(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                       warnings: bool) -> None:
    env = pipeline_env
    script = env.root / "lint.py"
    if warnings:
        # One long JSON line would push the formatted warning past the prompt limit if shown first.
        output = json.dumps([{"filePath": "demo.js", "padding": "x" * 13000, "messages": [
            {"severity": 1, "ruleId": "unused", "line": 4, "message": "unused variable"},
        ]}])
        diagnostic = f"print({output!r})"
    else:
        diagnostic = "print('cannot load demo settings', file=sys.stderr)"
    script.write_text(
        "from pathlib import Path\nimport sys\n"
        "if Path('answer.txt').read_text(encoding='utf-8').strip() == 'fixed': sys.exit(0)\n"
        f"{diagnostic}\nsys.exit(1)\n", encoding="utf-8",
    )
    env.config.project("demo").checks = [CheckSpec("lint", f'{{python}} "{script}"', parser="eslint-json")]
    sequence(env, monkeypatch, "broken,fixed")
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.round == 2
    prompt = env.history()[1]["stdin"]
    assert "lint: exit=1, timed_out=False, crashed=True, forbidden_hits=[]" in prompt
    if warnings:
        assert prompt.index("demo.js(4): warning unused: unused variable") < prompt.index("padding")
        assert "[truncated]" in prompt
    else:
        assert "cannot load demo settings" in prompt


def test_consecutive_exclusive_checks(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from orch.locks import test_lock_path

    env = pipeline_env
    project = env.config.project("demo")
    project.checks = [CheckSpec("types", env.command), CheckSpec("lint", env.command, exclusive=True),
                      CheckSpec("unit", env.command, exclusive=True)]
    path = test_lock_path(env.config.server.data_dir, project.name)
    original = pipeline.run_check
    observed = []

    def run_check(check: CheckSpec, worktree: Path, log_path: Path, **kwargs: Any) -> CheckResult:
        events = env.store.load("T1").events.read({"check", "lock"})
        observed.append((check.name, path.exists(), [event["name"] for event in events]))
        return original(check, worktree, log_path, **kwargs)

    monkeypatch.setattr(pipeline, "run_check", run_check)
    record = env.run()
    assert record.state == State.AWAITING_REVIEW
    assert observed == [("types", False, []), ("lint", True, ["types", "demo.tests"]),
                        ("unit", True, ["types", "demo.tests", "lint"])]
    assert len(record.events.read({"lock"})) == 1 and not path.exists()


@pytest.mark.parametrize("worker_temp", ["worktree", "inherit"])
def test_worker_temp_environment(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                 worker_temp: str) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    project.worker_temp = worker_temp
    project.build = BuildSpec(env.command)
    project.forbidden_paths.append(".orch-tmp/**")
    project.max_changed_files = 1
    inherited = env.root / "inherited-temp"
    inherited.mkdir()
    monkeypatch.setenv("TEMP", str(inherited))
    monkeypatch.setenv("TMP", str(inherited))
    monkeypatch.setenv("FAKE_CODEX_WRITE_TEMP", "1")
    sequence(env, monkeypatch, "broken,fixed")
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.round == 2
    expected = Path(record.meta["worktree"]) / ".orch-tmp" if worker_temp == "worktree" else inherited
    assert (expected / "worker-temp.txt").is_file()
    assert all(call["env"] == {"TEMP": str(expected), "TMP": str(expected)} for call in env.history())
    assert ".orch-tmp" not in json.dumps(record.events.read({"audit"}))
    assert record.meta["validation_outputs"] == []


def test_success_records_checked_tree(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    project.checks = [CheckSpec("lint", env.command), CheckSpec("unit", env.command)]
    record = env.run()
    assert record.state == State.AWAITING_REVIEW
    wt = open_worktree(project.repo, Path(record.meta["worktree"]), record.meta["branch"],
                       record.meta["base_commit"])
    tree = commit_tree(wt, exclude=set(), exclude_globs=[])
    prior = verified.find(env.config.server.data_dir, project.name, tree, project.check_list(),
                          prepare.digest(project.prepare, wt.path))
    assert prior and (prior.task, prior.round, prior.source) == (record.id, record.round, "task")


def test_check_edit_is_not_verified(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    env.config.project("demo").checks = [
        CheckSpec("edit", '''{python} -c "from pathlib import Path; Path('answer.txt').write_bytes(b'edit')"''')
    ]
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.meta["validation_outputs"] == ["answer.txt"]
    assert not (env.config.server.data_dir / "verified").exists()


@pytest.mark.parametrize("validation", ["build", "tests", "both"])
def test_validation_outputs_ignored(pipeline_env: PipelineEnv,
                                    monkeypatch: pytest.MonkeyPatch, validation: str) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    project.max_changed_files = 1
    project.forbidden_paths.append("out/**")
    validator = env.root / "validate.py"
    validator.write_text(
        "from pathlib import Path\n"
        "Path('out').mkdir(exist_ok=True)\n"
        "Path('out/artifact.bin').write_bytes(Path('answer.txt').read_bytes())\n"
        + validator.read_text(encoding="utf-8"), encoding="utf-8",
    )
    if validation == "build":
        project.build = BuildSpec(env.command)
    else:
        project.tests = [CommandTest("artifact", env.command)]
        if validation == "both":
            project.build = BuildSpec('{python} -c "print(123)"')
    sequence(env, monkeypatch, "broken,fixed")
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.round == 2
    assert all(event.get("reason") != "audit_violation" for event in record.events.read())
    audits = [event for event in record.events.read({"audit"}) if "violations" in event]
    assert audits[0]["ignored"] == []
    assert audits[1]["ignored"] == ["out/artifact.bin"]
    assert audits[1]["changed"] == audits[1]["round_changed"] == ["answer.txt"]
    assert audits[1]["forbidden"] == audits[1]["violations"] == []
    assert not audits[1]["too_many"]
    assert env.store.load("T1").meta["validation_outputs"] == ["out/artifact.bin"]
    assert not (env.config.server.data_dir / "verified").exists()
    assert "ignored 1 validation outputs" in build_report(record)


def test_unlimited_tokens_still_stops_at_fix_limit(pipeline_env: PipelineEnv,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    env.config.project("demo").build = BuildSpec(env.command)

    def turn(profile: Any, prompt: str, **kwargs: Any) -> WorkerTurn:
        return WorkerTurn("session", 0, "", 500000, 0, 0, 0, 0.1, False, False, [], True)

    monkeypatch.setattr(pipeline, "get_worker", lambda config, profile:
                        SimpleNamespace(name=profile.worker, run_turn=turn))
    record = env.run()
    assert record.round == 1 + env.config.limits.max_fix_rounds
    assert record.meta["tokens_billable"] == 500000 * record.round
    assert record.state == State.FAILED and record.events.tail(1)[0]["reason"] == "max_fix_rounds"
    assert " / no limit)" in build_report(record)


def test_max_fixes(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    set_acceptance(env, ["check: build"])
    env.config.project("demo").build = BuildSpec(env.command)
    env.config.limits.max_fix_rounds = 1
    monkeypatch.setenv("FAKE_CODEX_MODE", "broken")
    record = env.run()
    assert record.state == State.FAILED and record.round == 2
    assert record.events.tail(1)[0]["reason"] == "max_fix_rounds"
    assert not (env.config.server.data_dir / "verified").exists()
    assert "- Acceptance check build: failed" in build_report(record)
    assert len(env.history()) == 2 and record.meta["pid"] is None


@pytest.mark.parametrize("switch_worker", [False, True])
def test_escalation(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch, switch_worker: bool) -> None:
    env = pipeline_env
    env.config.project("demo").build = BuildSpec(env.command)
    env.config.limits.token_budget_per_task = 400
    if switch_worker:
        env.config.workers["other"] = replace(env.config.codex, name="other")
        env.config.profiles["deep"] = replace(env.config.profile("deep"), worker="other")
    sequence(env, monkeypatch, "broken,broken,fixed")
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.meta["profile"] == "deep"
    turns = record.events.read({"agent_turn"})
    assert turns[0]["session"] == turns[1]["session"]
    assert (turns[1]["session"] != turns[2]["session"]) == switch_worker
    assert all(turn["usage"] == "turn" and turn["tokens_in"] == 101 for turn in turns)
    assert record.meta["tokens_billable"] == 309
    assert not record.events.tail(1)[0].get("over_budget")
    raw = record.round_path(3, "codex.jsonl").read_text(encoding="utf-8")
    total = json.loads(raw.splitlines()[-1])["usage"]
    billable = total["input_tokens"] - total["cached_input_tokens"] + total["output_tokens"]
    assert billable == (103 if switch_worker else 309)
    models = [call["argv"][call["argv"].index("-m") + 1] for call in env.history()]
    assert models == ["fake-quick", "fake-quick", "fake-deep"]
    escalation = [event for event in record.events.read({"agent_event"}) if event["kind"] == "escalate"]
    assert len(escalation) == 1
    assert escalation[0]["from"] == "quick" and escalation[0]["to"] == "deep"
    assert escalation[0]["round"] == 2


@pytest.mark.parametrize("count", [30, 50, 51])
def test_default_task_guards(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    env = pipeline_env
    elapsed = 0

    def turn(profile: Any, prompt: str, **kwargs: Any) -> WorkerTurn:
        nonlocal elapsed
        assert kwargs["timeout_s"] == 120 * 60
        elapsed += 100 * 60
        cwd = kwargs["cwd"]
        for index in range(count - 1):
            (cwd / f"demo-{index}.txt").write_bytes(b"demo\n")
        (cwd / "answer.txt").write_bytes(b"broken\n" if elapsed == 6000 else b"fixed\n")
        return WorkerTurn("session", 0, "", 500000, 0, 0, 0, 6000, False, False, [], True)

    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(pipeline, "get_worker", lambda config, profile:
                        SimpleNamespace(name=profile.worker, run_turn=turn))
    env.config.project("demo").build = BuildSpec(env.command)
    record = env.run()
    assert record.state == State.AWAITING_REVIEW
    audit = record.events.read({"audit"})[-1]
    assert len(audit["changed"]) == count
    assert audit["too_many"] == (count > 50)
    if count > 50:
        assert record.events.tail(1)[0]["reason"] == "audit_violation"
        assert audit["violations"] == ["Changed 51 files; maximum is 50"]
    else:
        assert not audit["violations"] and record.round == 2
        assert record.meta["tokens_billable"] == 1000000
        assert not record.events.tail(1)[0].get("over_budget")
        if count == 30:
            meta = record.meta
            wt = open_worktree(env.config.project("demo").repo, Path(meta["worktree"]),
                               meta["branch"], meta["base_commit"])
            pack = packs.review_pack(env.config, record, wt)
            outside = pack.text.split("### Outside the files hint", 1)[1].partition("\n##")[0]
            assert outside.count("- demo-") == count - 1 and "answer.txt" not in outside


def test_audit_violation(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    set_acceptance(env, [{"check": "build"}])
    monkeypatch.setenv("FAKE_CODEX_MODE", "forbidden")
    env.config.project("demo").build = BuildSpec(env.command)
    record = env.run()
    assert record.state == State.AWAITING_REVIEW
    assert record.events.tail(1)[0]["reason"] == "audit_violation"
    audit = record.events.read({"audit"})[-1]
    assert audit["forbidden"] == ["protected.txt"] and audit["violations"]
    assert not record.events.read({"check"})
    report = build_report(record)
    assert "Forbidden paths changed: protected.txt" in report
    assert "- Acceptance check build: not run" in report


def test_acceptance_ignores_prior_round_on_audit_violation(pipeline_env: PipelineEnv,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    env.config.project("demo").checks = [CheckSpec("unit", env.command)]
    set_acceptance(env, ["check: unit"])
    sequence(env, monkeypatch, "broken,forbidden")
    record = env.run()
    assert record.round == 2 and record.events.tail(1)[0]["reason"] == "audit_violation"
    failed, = record.events.read({"check"})
    assert failed["round"] == 1 and not failed["ok"]
    assert "- Acceptance check unit: not run" in build_report(record)


def test_restarted_worker_keeps_submission_issues(pipeline_env: PipelineEnv,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    spec = parse_task(env.spec)
    a = env.store.create(replace(spec, id="A", source=None), "quick")
    a.events.append("review", verdict="pass", open_issues=[
        {"for": "C", "text": "Check parser."}, {"for": None, "text": "Only for B."}])
    a.update(state=State.MERGED.value)
    b = env.store.create(replace(spec, id="B", source=None, depends_on=["A"]), "quick")
    b.update(state=State.MERGED.value)
    task = replace(spec, id="C", source=None, depends_on=["B"])
    project = env.config.project("demo")
    draft = planner.build_spec_prompt(env.config, project, task.id, title=task.title, milestone=None,
                                      depends_on=task.depends_on, goal=None)
    record = pipeline.start_task(env.config, task, env.store)
    pack, = record.events.read({"pack"})
    assert pack["role"] == "worker"
    assert pack["carried"] == [{"from": "A", "for": "C", "text": "Check parser.",
                                "id": "A#1", "hash": "476629003b1ff3fc"}]
    assert record.events.read({"state", "pack"})[1] == pack
    monkeypatch.setenv("FAKE_CODEX_MODE", "fail")
    record = pipeline.drive_task(env.config, record)
    assert record.state == State.FAILED
    record.update(session=None)
    later = env.store.create(replace(spec, id="Later", source=None), "quick")
    later.events.append("review", verdict="pass", open_issues=[{"for": "C", "text": "Too late."}])
    later.update(state=State.MERGED.value)
    monkeypatch.setenv("FAKE_CODEX_MODE", "fixed")
    record = pipeline.drive_task(env.config, pipeline.reopen_task(env.store.load("C")))
    assert record.state == State.AWAITING_REVIEW
    first, restart = env.history()
    for turn in (first, restart):
        prompt = turn["stdin"]
        assert prompt.index(spec.body.strip()) < prompt.index("Check parser.") < prompt.index("Files hint:")
    assert record.events.read({"pack"}) == [pack]
    wt = open_worktree(project.repo, Path(record.meta["worktree"]), record.meta["branch"], record.meta["base_commit"])
    review = packs.review_pack(env.config, record, wt)
    assert "carried issues" in review.sections
    for text in (draft, first["stdin"], restart["stdin"], review.text):
        assert 'From A: "Check parser."' in text
        assert "Too late." not in text and "Only for B." not in text


def test_codex_failure(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_MODE", "fail")
    record = pipeline_env.run()
    assert record.state == State.FAILED
    error, = record.events.read({"error"})
    assert error["message"] == "Fake turn failed"
    assert error["reason"] == record.events.read({"state"})[-1]["reason"] == "worker_failed"
    assert [event["check"] for event in record.events.read({"audit"})] == ["sandbox_preflight"]
    assert record.meta["pid"] is None and (record.dir / "report.md").exists()


def test_worker_timeout(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    def turn(profile: Any, prompt: str, **kwargs: Any) -> WorkerTurn:
        return WorkerTurn(None, 7, "", 0, 0, 0, 0, 0.1, timed_out=True, aborted=False, errors=[], ok=False)

    monkeypatch.setattr(pipeline, "get_worker", lambda config, profile:
                        SimpleNamespace(name="antigravity", run_turn=turn))
    record = pipeline_env.run()
    assert record.state == State.FAILED
    error, = record.events.read({"error"})
    assert error["reason"] == record.events.read({"state"})[-1]["reason"] == "worker_timeout"
    assert error["message"] == "antigravity exited 7"


def test_kill_by_name_warning(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    def turn(profile: Any, prompt: str, **kwargs: Any) -> WorkerTurn:
        kwargs["on_event"]({"kind": "command", "cmd": "taskkill /IM python.exe", "exit": 0})
        return WorkerTurn("session", 0, "", 0, 0, 0, 0, 0.1, False, False, [], True)

    monkeypatch.setattr(pipeline, "get_worker", lambda config, profile:
                        SimpleNamespace(name=profile.worker, run_turn=turn))
    record = pipeline_env.run()
    assert record.state == State.AWAITING_REVIEW
    warning, audit = record.events.read({"audit"})
    assert (warning["round"], warning["warning"], warning["cmd"]) == (
        1, "kill_by_name", "taskkill /IM python.exe",
    )
    assert audit["violations"] == []
    assert "- Warnings:\n  - kill_by_name: taskkill /IM python.exe" in build_report(record)


@pytest.mark.parametrize("saved_session", [True, False])
def test_unavailable_retry(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                           saved_session: bool) -> None:
    env = pipeline_env
    env.config.limits.unavailable_backoff_s = [0]
    mode = "unavailable" if saved_session else "unavailable_without_session"
    sequence(env, monkeypatch, f"{mode},fixed")
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.round == 1
    first, second = env.history()
    interrupted, success = record.events.read({"agent_turn"})
    assert interrupted["unavailable"] and not success["unavailable"]
    assert interrupted["round"] == success["round"] == 1
    assert record.meta["tokens_billable"] == 6 + 103
    if saved_session:
        assert second["argv"][1] == "resume"
        assert second["argv"][-2] == interrupted["session"] == success["session"]
        assert second["stdin"] == (
            "Your previous turn was interrupted by a model service error. Continue the task from where you "
            "stopped; inspect the current changes first."
        )
    else:
        assert second["argv"][1] != "resume"
        assert second["stdin"] == first["stdin"] and interrupted["session"] is None
    error, = record.events.read({"error"})
    assert error["reason"] == "worker_unavailable" and error["attempt"] == 1
    assert error["message"] == "Reconnecting... 1/5 (Selected model is at capacity...)"


@pytest.mark.parametrize("retries", [0, 2])
def test_unavailable_exhausted(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                               retries: int) -> None:
    env = pipeline_env
    env.config.limits.unavailable_retries = retries
    env.config.limits.unavailable_backoff_s = [7]
    delays = []

    class Abort(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            delays.append(timeout)
            return False

    monkeypatch.setenv("FAKE_CODEX_MODE", "unavailable")
    record = env.run(RunOptions(abort=Abort()))
    assert record.state == State.FAILED and record.events.tail(1)[0]["reason"] == "worker_unavailable"
    assert delays == [7] * retries
    assert [e["attempt"] for e in record.events.read({"error"})] == list(range(1, retries + 2))
    assert len(env.history()) == retries + 1
    assert all(e["unavailable"] for e in record.events.read({"agent_turn"}))


@pytest.mark.parametrize("user_abort", [True, False])
def test_unavailable_backoff_stops(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                   user_abort: bool) -> None:
    pipeline_env.config.limits.task_timeout_min = 1
    pipeline_env.config.limits.unavailable_backoff_s = [120]
    elapsed = 0.0

    class Abort(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            nonlocal elapsed
            assert timeout == 60
            if user_abort:
                self.set()
            else:
                elapsed += timeout
            return self.is_set()

    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setenv("FAKE_CODEX_MODE", "unavailable")
    record = pipeline_env.run(RunOptions(abort=Abort()))
    if user_abort:
        assert record.state == State.ABANDONED and record.events.tail(1)[0]["reason"] == "aborted"
    else:
        assert record.state == State.FAILED and record.events.tail(1)[0]["reason"] == "task_timeout"
    assert len(pipeline_env.history()) == 1


def test_quota_resume_excludes_wait_from_task_timeout(pipeline_env: PipelineEnv,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    env.config.limits.quota_default_wait_min = 2
    env.config.limits.task_timeout_min = 1
    env.config.limits.unavailable_retries = 0
    monkeypatch.setenv("FAKE_CODEX_MODE", "quota_once")
    start = datetime(2026, 12, 10, tzinfo=timezone.utc)
    elapsed = 0.0
    delays: list[float] = []

    def now() -> datetime:
        return start + timedelta(seconds=elapsed)

    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(pipeline, "datetime", SimpleNamespace(now=now))
    until = start + timedelta(minutes=2)

    class AdvanceClock(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            nonlocal elapsed
            assert timeout is not None and timeout <= 60
            assert len(env.history()) == 1
            block = worker_block(env.config.server.data_dir, "codex", now())
            assert block is not None and block.until == until and block.task == "T1"
            assert env.store.load("T1").state == State.CODING
            delays.append(timeout)
            elapsed += timeout
            return False

    record = env.run(RunOptions(abort=AdvanceClock()))
    assert record.state == State.AWAITING_REVIEW and delays == [60, 60]
    assert [event["quota"] for event in record.events.read({"agent_turn"})] == [True, False]
    error, = record.events.read({"error"})
    assert error["reason"] == "worker_quota" and datetime.fromisoformat(error["until"]) == until
    wait, resume = record.events.read({"quota"})
    assert wait["phase"] == "wait" and resume["phase"] == "resume"
    assert wait["worker"] == resume["worker"] == "codex" and resume["waited_s"] == 120
    _, second = env.history()
    assert second["argv"][1] == "resume" and second["argv"][-2] == record.meta["session"]
    assert second["stdin"] == (
        "Your previous turn stopped because the model provider's usage quota was exhausted. The quota has "
        "refreshed; continue the task from where you stopped and inspect the current changes first."
    )
    assert not (env.config.server.data_dir / "workers" / "codex.quota.json").exists()


@pytest.mark.parametrize("abort_wait", [False, True])
def test_quota_wait_stops_at_limit_or_abort(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                           abort_wait: bool) -> None:
    env = pipeline_env
    env.config.limits.quota_max_wait_h = 1
    env.config.limits.quota_default_wait_min = 2 if abort_wait else 120
    monkeypatch.setenv("FAKE_CODEX_MODE", "quota")

    class StopWaiting(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert abort_wait and timeout == 60
            self.set()
            return True

    record = env.run(RunOptions(abort=StopWaiting()))
    assert len(env.history()) == 1
    assert record.state == (State.ABANDONED if abort_wait else State.FAILED)
    assert record.events.read({"state"})[-1]["reason"] == ("aborted" if abort_wait else "worker_quota")
    assert [event["phase"] for event in record.events.read({"quota"})] == (["wait"] if abort_wait else [])


def test_window_full_before_first_turn(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    data_dir = env.config.server.data_dir
    reset = int(time.time()) + 600
    log = env.root / "requests.jsonl"
    env.config.codex.env.update(FAKE_CODEX_APP_LOG=str(log), FAKE_CODEX_RATE_LIMITS=json.dumps({
        "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": reset},
    }))
    waits = []

    class ResetWindow(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert timeout == 60 and not (env.root / "history.jsonl").exists()
            block = worker_block(data_dir, "codex", datetime.now().astimezone())
            assert block and block.until.timestamp() == reset + env.config.limits.quota_margin_s
            assert block.task == "T1" and "primary" in block.message
            waits.append(timeout)
            assert len(waits) <= 3
            if len(waits) >= 2:
                assert clear_worker(data_dir, "codex")
            if len(waits) == 3:
                # Clearing a block without a reset led to another pause.
                env.config.codex.env["FAKE_CODEX_RATE_LIMITS"] = '{"primary":{"usedPercent":0}}'
            return False

    record = env.run(RunOptions(abort=ResetWindow()))
    assert record.state == State.AWAITING_REVIEW and len(env.history()) == 1
    assert waits == [60, 60, 60] and log.read_text(encoding="utf-8").count("account/rateLimits/read") == 3
    assert [event["phase"] for event in record.events.read({"quota"})] == ["wait", "resume"]


def test_mid_turn_window_resume(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    sequence(env, monkeypatch, "hang,fixed")
    reset = int(time.time()) + 600
    monkeypatch.setattr("orch.workers.codex._QUOTA_INTERVAL_S", 0.3)
    # The window fills only after the first turn starts.
    env.config.codex.env["FAKE_CODEX_APP_MODE"] = "after-start"
    env.config.codex.env["FAKE_CODEX_RATE_LIMITS"] = json.dumps({
        "secondary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": reset},
    })

    class Renew(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert len(env.history()) == 1
            env.config.codex.env.pop("FAKE_CODEX_RATE_LIMITS")
            assert clear_worker(env.config.server.data_dir, "codex")
            return False

    record = env.run(RunOptions(abort=Renew()))
    assert record.state == State.AWAITING_REVIEW
    first, second = record.events.read({"agent_turn"})
    assert first["quota"] and not second["quota"] and first["session"] == second["session"]
    assert env.history()[1]["argv"][-2] == first["session"]
    error, = record.events.read({"error"})
    assert datetime.fromisoformat(error["until"]).timestamp() == reset + env.config.limits.quota_margin_s


def test_unknown_quota_runs_normally(pipeline_env: PipelineEnv) -> None:
    pipeline_env.config.codex.env["FAKE_CODEX_APP_MODE"] = "error"
    record = pipeline_env.run()
    assert record.state == State.AWAITING_REVIEW and len(pipeline_env.history()) == 1
    assert not record.events.read({"quota"})


def test_existing_quota_wait_before_first_turn(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    data_dir = env.config.server.data_dir
    until = datetime.now().astimezone() + timedelta(minutes=5)
    block_worker(data_dir, "codex", until, "rate limited", "other")

    class ClearBlock(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert timeout == 60
            assert not (env.root / "history.jsonl").exists()
            assert clear_worker(data_dir, "codex")
            return False

    record = env.run(RunOptions(abort=ClearBlock()))
    assert record.state == State.AWAITING_REVIEW and len(env.history()) == 1
    wait, resume = record.events.read({"quota"})
    assert wait["phase"] == "wait" and datetime.fromisoformat(wait["until"]) == until
    assert resume["phase"] == "resume"
    assert not record.events.read({"error"})


def assert_dead(pid: int) -> None:
    try:
        process = psutil.Process(pid)
        process.wait(timeout=3)
    except psutil.NoSuchProcess:
        return
    except psutil.TimeoutExpired:
        kill_tree(pid)
        pytest.fail(f"Process {pid} survived abort")
    assert not process.is_running() or process.status() == psutil.STATUS_ZOMBIE


def test_abort_file_kills_tree(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    monkeypatch.setenv("FAKE_CODEX_MODE", "hang")
    # A finite fallback ensures a broken poller cannot hang the test suite.
    env.config.limits.turn_timeout_min = 0.15
    observed = threading.Event()

    def cancel() -> None:
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            try:
                log = json.loads((env.root / "received.json").read_text(encoding="utf-8"))
                if log.get("child_pid"):
                    (env.store.tasks_dir / "T1" / "ABORT").touch()
                    observed.set()
                    return
            except (FileNotFoundError, ValueError):
                pass
            time.sleep(0.02)

    thread = threading.Thread(target=cancel)
    thread.start()
    try:
        record = env.run()
    finally:
        thread.join(timeout=7)
    assert observed.is_set()
    assert record.state == State.ABANDONED and record.meta["pid"] is None
    assert not any(t.name == "orch-abort-T1" for t in threading.enumerate())
    log = json.loads((env.root / "received.json").read_text(encoding="utf-8"))
    assert_dead(log["pid"])
    assert_dead(log["child_pid"])


@pytest.mark.parametrize("with_build", [False, True])
def test_test_failure_fix(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                          with_build: bool) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    if with_build:
        project.build = BuildSpec('{python} -c "print(123)"')
    project.tests = [CommandTest("smoke", env.command)]
    sequence(env, monkeypatch, "broken,fixed")
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.round == 2
    checks = record.events.read({"check"})
    expected = [("smoke", False), ("smoke", True)]
    if with_build:
        expected = [("build", True), ("smoke", False), ("build", True), ("smoke", True)]
    assert [(check["name"], check["ok"]) for check in checks] == expected
    prompt = env.history()[1]["stdin"]
    for text in ("smoke check failed", "smoke: exit=1", "timed_out=False", "crashed=True",
                 "forbidden_hits=[]", "expected fixed"):
        assert text in prompt
    states = transitions(record)
    assert states.count("fixing") == 1
    assert states[states.index("fixing") + 1] == "checking"
    assert "Check smoke: ok=True" in build_report(record)


@pytest.mark.parametrize("budget", [102, 103])
def test_billable_budget(pipeline_env: PipelineEnv, budget: int) -> None:
    env = pipeline_env
    env.config.limits.token_budget_per_task = budget
    env.config.project("demo").tests = [CommandTest("smoke", env.command)]
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.meta["tokens_billable"] == 103
    assert record.events.tail(1)[0].get("over_budget", False) == (budget < 103)
    smoke, = record.events.read({"check"})
    assert smoke["name"] == "smoke" and smoke["ok"]
    assert not record.events.read({"error"})
    assert f"Billable tokens: 103 (this cycle: 103 / {budget})" in build_report(record)


@pytest.mark.parametrize("last_turn", ["fixed", "broken"])
def test_cumulative_budget(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                           last_turn: str) -> None:
    env = pipeline_env
    env.config.project("demo").build = BuildSpec(env.command)
    env.config.limits.token_budget_per_task = 150
    sequence(env, monkeypatch, "broken," + last_turn)
    record = env.run()
    assert record.meta["tokens_billable"] == 206
    if last_turn == "fixed":
        assert record.state == State.AWAITING_REVIEW
        assert record.events.tail(1)[0]["over_budget"]
    else:
        assert record.state == State.FAILED
        assert record.events.tail(1)[0]["reason"] == "token_budget"
    assert [event["name"] for event in record.events.read({"check"})] == ["build", "build"]
    assert len([event for event in record.events.read({"audit"}) if "violations" in event]) == 2


def test_rework_budget_base(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    env.config.limits.token_budget_per_task = 150
    record = env.run()
    comments = env.root / "comments.md"
    comments.write_text("Fix this.", encoding="utf-8")
    # A task submitted with a numeric budget retains it under the new defaults.
    env.config.limits.token_budget_per_task = None
    record.update(review_comments_path=str(comments), driver_recoveries=1)
    record.transition(State.CHANGES_REQUESTED)
    env.config.project("demo").build = BuildSpec(env.command)
    sequence(env, monkeypatch, "broken,fixed")
    pipeline.drive_task(env.config, record)
    assert record.state == State.AWAITING_REVIEW
    assert record.meta["driver_recoveries"] == 1
    assert record.meta["budget_base"] == 103
    assert record.meta["tokens_billable"] == 309
    assert len(env.history()) == 3
    assert "Billable tokens: 309 (this cycle: 206 / 150)" in build_report(record)


def test_task_timeout(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    elapsed = [0.0]
    worker = pipeline.get_worker(pipeline_env.config, pipeline_env.config.profile("quick"))
    original = worker.run_turn

    def turn(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        elapsed[0] = 61
        return result

    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    monkeypatch.setattr(pipeline, "get_worker", lambda config, profile:
                        SimpleNamespace(name=profile.worker, run_turn=turn))
    pipeline_env.config.limits.task_timeout_min = 1
    record = pipeline_env.run()
    assert record.state == State.FAILED and record.events.tail(1)[0]["reason"] == "task_timeout"


def test_preparation_exception(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    env.config.project("demo").base_branch = "missing-branch"
    with pytest.raises(WorktreeError, match="missing-branch"):
        env.run()
    record = env.store.load("T1")
    assert record.state == State.FAILED and record.meta["pid"] is None
    assert record.events.read({"error"})[0]["error_type"] == "WorktreeError"
    assert "No worktree" in (record.dir / "report.md").read_text(encoding="utf-8")


def test_keyboard_interrupt(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    abort = threading.Event()

    def interrupt(*args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(pipeline, "get_worker", lambda config, profile:
                        SimpleNamespace(name=profile.worker, run_turn=interrupt))
    record = pipeline_env.run(RunOptions(abort=abort))
    assert record.state == State.ABANDONED and abort.is_set()
    assert record.meta["pid"] is None and (record.dir / "report.md").exists()


def test_pre_cancelled(pipeline_env: PipelineEnv) -> None:
    abort = threading.Event()
    abort.set()
    record = pipeline_env.run(RunOptions(abort=abort))
    assert record.state == State.ABANDONED and record.meta["worktree"] is None
    assert not (pipeline_env.root / "history.jsonl").exists()


def test_in_place_and_override(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    env.config.project("demo").isolation = "in-place"
    record = env.run(RunOptions(profile="deep"))
    assert record.state == State.AWAITING_REVIEW and record.meta["profile"] == "deep"
    assert Path(record.meta["worktree"]) == env.config.project("demo").repo
    assert record.meta["branch"] == "main"
    assert "answer.txt" in build_report(record)


@pytest.mark.parametrize("step", ["build", "test"])
def test_abort_during_validation(pipeline_env: PipelineEnv, step: str) -> None:
    env = pipeline_env
    script = env.root / "hang.py"
    ready = env.root / "validation.pid"
    script.write_text(
        "import os, sys, time\nfrom pathlib import Path\n"
        "Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(60)\n", encoding="utf-8",
    )
    command = '{python} "' + str(script) + '" "' + str(ready) + '"'
    project = env.config.project("demo")
    if step == "build":
        project.build = BuildSpec(command, timeout_min=0.15)
    else:
        project.tests = [CommandTest("hanging", command, timeout_sec=9)]
    abort = threading.Event()
    finished = threading.Event()

    def cancel() -> None:
        while not finished.wait(0.02):
            if ready.exists() and ready.read_text(encoding="utf-8").strip():
                abort.set()
                return

    thread = threading.Thread(target=cancel)
    thread.start()
    try:
        record = env.run(RunOptions(abort=abort))
    finally:
        finished.set()
        thread.join()
    assert abort.is_set() and record.state == State.ABANDONED
    validation, = record.events.read({"check"})
    assert validation["name"] == ("build" if step == "build" else "hanging")
    assert validation["aborted"] and not validation["ok"] and not validation["timed_out"]
    assert record.meta["pid"] is None
    assert_dead(int(ready.read_text(encoding="utf-8")))


def test_report_write_failure_clears_pid(pipeline_env: PipelineEnv,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    original = Path.write_text

    def write(path: Path, *args: Any, **kwargs: Any) -> int:
        if path.name == "report.md":
            raise OSError("report disk failure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write)
    with pytest.raises(StoreError, match="report.md.*report disk failure"):
        pipeline_env.run()
    record = pipeline_env.store.load("T1")
    assert record.state == State.FAILED and record.meta["pid"] is None
    assert record.events.read({"error"})[-1]["error_type"] == "StoreError"


def test_missing_standing_rules(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    env.config.project("demo").standing_rules = env.root / "missing-rules.md"
    with pytest.raises(ConfigError, match="projects.demo.standing_rules"):
        env.run()
    record = env.store.load("T1")
    assert record.state == State.FAILED and record.meta["pid"] is None
    assert (record.dir / "report.md").exists()


@pytest.mark.parametrize("destination", ["claude", "another-codex"])
def test_escalation_switches_worker(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                    destination: str) -> None:
    env = pipeline_env
    env.config.workers[destination] = (
        ClaudeCodeConfig(destination, "unused-claude", []) if destination == "claude"
        else replace(env.config.codex, name=destination)
    )
    env.config.profiles["deep"] = replace(env.config.profile("deep"), worker=destination)
    env.config.routing.escalate_after_fix_rounds = 1
    env.config.project("demo").build = BuildSpec(env.command)
    monkeypatch.setenv("FAKE_CODEX_MODE", "broken")
    original = pipeline.get_worker
    calls: list[dict] = []
    cost = 0.125 if destination == "claude" else None

    def turn(profile: Any, prompt: str, **kwargs: Any) -> WorkerTurn:
        calls.append({"profile": profile, "prompt": prompt, **kwargs})
        (kwargs["cwd"] / "answer.txt").write_text("fixed\n", encoding="utf-8")
        (kwargs["out_dir"] / f"r{kwargs['round']}.final.md").write_text("fixed", encoding="utf-8")
        return WorkerTurn("new-worker-session", 0, "fixed", 20, 5, 3, 0,
                          0.1, False, False, [], True, cost_usd=cost)

    def worker(config: Config, profile: Any) -> Any:
        if profile.worker == destination:
            return SimpleNamespace(name=destination, run_turn=turn)
        return original(config, profile)

    monkeypatch.setattr(pipeline, "get_worker", worker)
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.round == 2
    assert len(calls) == 1 and calls[0]["resume_session"] is None
    assert calls[0]["prompt"].startswith(env.history()[0]["stdin"])
    assert "## Previous attempt" in calls[0]["prompt"]
    assert "build check failed in round 1" in calls[0]["prompt"]
    assert "expected fixed" in calls[0]["prompt"]
    switches = [event for event in record.events.read({"agent_event"}) if event["kind"] == "worker_switch"]
    assert len(switches) == 1 and switches[0]["from"] == "codex" and switches[0]["to"] == destination
    turns = record.events.read({"agent_turn"})
    assert turns[0]["session"] != turns[1]["session"] == "new-worker-session"
    assert turns[1]["worker"] == destination and turns[1]["cost_usd"] == cost
    assert record.meta["tokens_billable"] == 121 and record.meta["profile"] == "deep"


@pytest.mark.parametrize("worker,build,tests,required,expected", [
    (None, True, True, False, "orchestrator"),
    ("codex", True, None, False, "agent+verify"),
    ("other", True, True, False, "orchestrator"),
    ("codex", True, False, True, "orchestrator"),
    ("codex", True, True, True, "agent+verify"),
    ("codex", False, True, False, "orchestrator"),
])
def test_validation_auto(pipeline_env: PipelineEnv, worker: str | None, build: bool,
                         tests: bool | None, required: bool, expected: str) -> None:
    from orch.doctor import capabilities_path

    env = pipeline_env
    project = env.config.project("demo")
    if required:
        project.tests = [CommandTest("check", env.command)]
    if worker is not None:
        path = capabilities_path(env.config, project.name)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"worker": worker, "capabilities": {
            "sandbox_build": build, "sandbox_tests": tests,
        }}), encoding="utf-8")
    assert pipeline.resolve_validation_mode(env.config, project, "codex") == expected
    for explicit in ("orchestrator", "agent+verify"):
        project.validation = explicit
        assert pipeline.resolve_validation_mode(env.config, project, "other") == explicit


@pytest.mark.parametrize("empty", [True, False])
def test_validation_auto_checks(pipeline_env: PipelineEnv, empty: bool) -> None:
    from orch.doctor import capabilities_path

    env = pipeline_env
    project = env.config.project("demo")
    project.checks = [] if empty else [CheckSpec("unit", env.command)]
    path = capabilities_path(env.config, project.name)
    path.parent.mkdir(parents=True)
    for capabilities, expected in [
        ({"sandbox_build": True, "sandbox_tests": True}, "orchestrator"),
        ({"sandbox_build": False, "sandbox_checks": True}, "agent+verify"),
    ]:
        path.write_text(json.dumps({"worker": "codex", "capabilities": capabilities}), encoding="utf-8")
        assert pipeline.resolve_validation_mode(env.config, project, "codex") == expected
        assert pipeline.resolve_validation_mode(env.config, project, "other") == "orchestrator"


def test_agent_validation(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    project.validation = "agent+verify"
    project.artifact_paths = ["**/*.obj"]
    project.forbidden_paths.append("**/*.obj")
    project.max_changed_files = 1
    project.build = BuildSpec(env.command)
    project.tests = [CommandTest("check", env.command)]
    monkeypatch.setenv("FAKE_CODEX_VALIDATION", "1")
    record = env.run()
    assert record.state == State.AWAITING_REVIEW
    assert record.meta["validation_mode"] == "agent+verify"
    coding = next(e for e in record.events.read({"state"}) if e["to"] == "coding")
    assert coding["validation_mode"] == "agent+verify"
    turn = record.events.read({"agent_turn"})[0]
    assert turn["validation_mode"] == "agent+verify" and turn["self_validation_runs"] == 2
    audit = record.events.read({"audit"})[-1]
    assert audit["changed"] == ["answer.txt"] and audit["ignored"] == ["build.obj"]
    assert not (env.config.server.data_dir / "verified").exists()
    assert not audit["violations"]
    checks = record.events.read({"check"})
    assert [(event["name"], event["ok"]) for event in checks] == [("build", True), ("check", True)]
    prompt = env.history()[0]["stdin"]
    assert "{python}" not in prompt and sys.executable in prompt
    assert record.meta["worktree"] in prompt and "Do not build" not in prompt
    assert "build.obj" not in build_report(record)


@pytest.mark.parametrize("outcome", ["release", "abort"])
def test_exclusive_tests_wait(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                              outcome: str) -> None:
    from orch.locks import FileLock, test_lock_path

    env = pipeline_env
    project = env.config.project("demo")
    env.config.limits.task_timeout_min = 1
    elapsed = 0
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: elapsed))
    project.exclusive_tests = True
    project.build = BuildSpec(env.command)
    project.tests = [CommandTest("smoke", env.command, timeout_sec=0.1)]
    abort = threading.Event()
    waiting = threading.Event()
    release = threading.Event()
    path = test_lock_path(env.config.server.data_dir, project.name)
    original_enter = FileLock.__enter__

    def enter(lock: FileLock) -> FileLock:
        if lock.timeout == 0.05:
            waiting.set()
        return original_enter(lock)

    monkeypatch.setattr(FileLock, "__enter__", enter)
    called: list[float] = []

    original_check = pipeline.run_check

    def run_check(check: CheckSpec, worktree: Path, log_path: Path, **kwargs: Any) -> CheckResult:
        if check.name == "build":
            return original_check(check, worktree, log_path, **kwargs)
        assert release.is_set()
        assert path.exists()
        called.append(check.timeout_sec)
        return CheckResult(check.name, True, 0, False, False, 0, False, [], [], [], [], False, log_path)

    monkeypatch.setattr(pipeline, "run_check", run_check)
    observed: list[bool] = []
    holder = FileLock(path, timeout=1)
    with holder:
        def control() -> None:
            nonlocal elapsed
            if not waiting.wait(10):
                abort.set()
                return
            observed.append(env.store.load("T1").state == State.CHECKING)
            # Wait through several lock attempts, past both the task and check timeouts.
            elapsed += 120
            time.sleep(0.2)
            if outcome == "abort":
                abort.set()
            else:
                release.set()
                holder.__exit__(None, None, None)

        thread = threading.Thread(target=control)
        thread.start()
        try:
            record = env.run(RunOptions(abort=abort))
        finally:
            thread.join(timeout=11)
    assert observed == [True]
    build = record.events.read({"check"})[0]
    assert build["name"] == "build" and build["ok"]  # build runs with lock held
    if outcome == "release":
        assert record.state == State.AWAITING_REVIEW
        assert called == [0.1]
        locks = record.events.read({"lock"})
        assert len(locks) == 1 and locks[0]["waited_s"] == 120
    else:
        assert not called and not record.events.read({"lock"})
        assert record.state == State.ABANDONED
        assert record.events.tail(1)[0]["reason"] == "aborted"



def test_inplace_prep_failure_keeps_worktree_diff_in_report(pipeline_env: PipelineEnv) -> None:
    from orch.config import Project

    repo = pipeline_env.config.project("demo").repo
    (repo / "README.md").write_text("dirty change\n", encoding="utf-8")
    pipeline_env.config.projects["demo"] = replace(
        pipeline_env.config.project("demo"),
        isolation="in-place",
        base_branch="other-branch",
    )
    with pytest.raises(WorktreeError, match="other-branch"):
        pipeline_env.run()
    report = (pipeline_env.store.load("T1").dir / "report.md").read_text(encoding="utf-8")
    assert "(No worktree.)" not in report
    assert "README.md" in report


def configure_install(env: PipelineEnv, name: str = "answer.txt") -> None:
    project = env.config.project("demo")
    with (project.repo / ".git/info/exclude").open("a", encoding="utf-8") as excludes:
        excludes.write("\ninstalled.tmp\n")
    installer = env.root / "install.py"
    installer.write_text(
        "from pathlib import Path\n"
        f"Path('installed.tmp').write_bytes(Path('{name}').read_bytes())\n", encoding="utf-8",
    )
    project.prepare = [PrepareSpec(f'{{python}} "{installer}"', inputs=[name])]
    check = env.root / "installed.py"
    check.write_text(
        "from pathlib import Path\n"
        f"assert Path('installed.tmp').read_bytes() == Path('{name}').read_bytes()\n", encoding="utf-8",
    )
    project.checks = [CheckSpec("installed", f'{{python}} "{check}"')]


def test_prepare_once_through_fix_and_rework(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    configure_install(env, "protected.txt")
    project = env.config.project("demo")
    assert project.checks
    project.checks.append(CheckSpec("answer", env.command))
    sequence(env, monkeypatch, "broken,fixed,fixed")
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.round == 2
    comments = env.root / "comments.md"
    comments.write_text("Check again.", encoding="utf-8")
    record.update(review_comments_path=str(comments))
    record.transition(State.CHANGES_REQUESTED)
    pipeline.drive_task(env.config, record)
    assert record.state == State.AWAITING_REVIEW
    events = record.events.read({"prepare", "agent_turn"})
    assert [event["type"] for event in events] == ["prepare", "agent_turn", "agent_turn", "agent_turn"]
    assert events[0]["round"] == 1 and events[0]["ok"] and events[0]["changed_inputs"] == []
    assert Path(events[0]["log_path"]).is_file()
    assert all("Do not run package installs" in turn["stdin"] for turn in env.history())


@pytest.mark.parametrize("timeout", [False, True])
def test_prepare_failure(pipeline_env: PipelineEnv, timeout: bool) -> None:
    env = pipeline_env
    action = "import time; time.sleep(30)" if timeout else "raise SystemExit(5)"
    env.config.project("demo").prepare = [
        PrepareSpec(f'{{python}} -c "print(123, flush=True); {action}"', timeout_sec=1 if timeout else 30),
    ]
    record = env.run()
    assert record.state == State.FAILED and not record.events.read({"agent_turn", "check"})
    assert record.events.read({"state"})[-1]["reason"] == "prepare_failed"
    event, = record.events.read({"prepare"})
    assert not event["ok"] and event["timed_out"] == timeout
    error, = record.events.read({"error"})
    assert error["reason"] == "prepare_failed"
    if not timeout:
        assert "123" in error["log_tail"]


def test_prepare_block_reopen_and_restore(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    configure_install(env)
    record = env.run()
    for attempt in range(2):
        if attempt:
            pipeline.drive_task(env.config, pipeline.reopen_task(record))
        assert record.state == State.FAILED
        assert record.events.read({"state"})[-1]["reason"] == "dependency_change"
        error = record.events.read({"error"})[-1]
        assert error["changed_inputs"] == ["answer.txt"] and len(error["digest"]) == 64
        assert "orch approve T1 --dependencies" in error["hint"]
        assert not record.events.read({"check"}) and "accepted_prepare" not in record.meta
        assert len(record.events.read({"prepare"})) == len(env.history()) == 1
    path = Path(record.meta["worktree"]) / "answer.txt"
    path.write_bytes((env.config.project("demo").repo / path.name).read_bytes())
    pipeline.drive_task(env.config, pipeline.reopen_task(record))
    assert record.state == State.AWAITING_REVIEW and record.events.read({"check"})[-1]["ok"]
    assert len(record.events.read({"prepare"})) == 1 and not record.meta.get("accepted_prepare")


def test_worker_restores_prepare_input(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    configure_install(env)
    run_turn = pipeline._TaskDriver._run_worker_turn

    def restore(driver: pipeline._TaskDriver, prompt: str, cwd: Path) -> WorkerTurn:
        path = cwd / "answer.txt"
        original = path.read_bytes()
        turn = run_turn(driver, prompt, cwd)
        assert path.read_bytes() != original
        path.write_bytes(original)
        return turn

    monkeypatch.setattr(pipeline._TaskDriver, "_run_worker_turn", restore)
    record = env.run()
    assert record.state == State.AWAITING_REVIEW and record.events.read({"check"})[-1]["ok"]
    assert len(record.events.read({"prepare"})) == 1
    assert not record.events.read({"human", "error"})


def test_failure_invalidates_concurrent_success(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    project.checks = [CheckSpec("unit", '{python} -c "raise SystemExit(1)"')]
    env.config.limits.max_fix_rounds = 0
    tree_for = pipeline.commit_tree
    run = pipeline.run_check
    keys = []

    def seed(*args: Any, **kwargs: Any) -> str:
        tree = tree_for(*args, **kwargs)
        key = env.config.server.data_dir, project.name, tree, project.check_list(), prepare.digest([], project.repo)
        verified.write(*key, task="A", round=1, source="task")
        keys.append(key)
        return tree

    def concurrent(*args: Any, **kwargs: Any) -> CheckResult:
        assert verified.find(*keys[-1]) is None
        verified.write(*keys[-1], task="B", round=1, source="task")
        return run(*args, **kwargs)

    monkeypatch.setattr(pipeline, "commit_tree", seed)
    monkeypatch.setattr(pipeline, "run_check", concurrent)
    record = env.run()
    assert record.state == State.FAILED
    failure, = record.events.read({"check"})
    assert not failure["ok"] and verified.find(*keys[-1]) is None


def test_rework_retries_keep_comments(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_env
    record = env.run()
    ops.review(env.config, env.store, record.id, verdict="changes_requested", comments="Fix demo", by="api")
    env.config.limits.quota_default_wait_min = 1
    env.config.limits.unavailable_backoff_s = [0]
    sequence(env, monkeypatch, "quota,unavailable,fixed")
    now = datetime.now().astimezone()
    monkeypatch.setattr(pipeline, "datetime", SimpleNamespace(now=lambda: now))

    class AdvanceClock(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            nonlocal now
            assert timeout is not None
            now += timedelta(seconds=timeout)
            return False

    record = pipeline.drive_task(env.config, env.store.load(record.id), RunOptions(abort=AdvanceClock()))
    assert [event["phase"] for event in record.events.read({"quota"})] == ["wait", "resume"]
    assert record.state == State.AWAITING_REVIEW and not record.meta["review_pending"]
    first, quota, unavailable, success = env.history()
    assert "Fix demo" not in first["stdin"]
    assert all("Fix demo" in call["stdin"] for call in (quota, unavailable, success))
    assert "quota" in unavailable["stdin"] and "model service error" in success["stdin"]


@pytest.mark.parametrize("reason", ["prepare_failed", "dependency_change"])
def test_rework_after_install_failure(pipeline_env: PipelineEnv, reason: str) -> None:
    env = pipeline_env
    record = env.run()
    ops.review(env.config, env.store, record.id, verdict="changes_requested", comments="Fix demo", by="cli")
    project = env.config.project("demo")
    if reason == "prepare_failed":
        project.prepare = [PrepareSpec('{python} -c "raise SystemExit(1)"')]
    else:
        configure_install(env)
    record = pipeline.drive_task(env.config, env.store.load(record.id))
    assert record.state == State.FAILED and record.events.read({"state"})[-1]["reason"] == reason
    assert record.meta["review_pending"] and len(env.history()) == 1
    if reason == "dependency_change":
        digest = record.events.read({"error"})[-1]["digest"]
        ops.accept_dependencies(env.config, env.store, record.id, digest=digest, by="cli",
                                launch=lambda task: 123, run_schedule=lambda *args, **kwargs: [])
        record = env.store.load(record.id)
    else:
        project.prepare = []
        pipeline.reopen_task(record)
    assert record.meta["resume_mode"] == "rework"
    pipeline.drive_task(env.config, record)
    assert record.state == State.AWAITING_REVIEW and record.round == 3
    reopened = transitions(record)
    start = reopened.index("failed") + 1
    assert reopened[start:start + 3] == ["queued", "preparing", "coding"]
    assert "Fix demo" in env.history()[-1]["stdin"] and not record.meta["review_pending"]


@pytest.mark.parametrize("auto", [False, True])
def test_interrupted_install_requires_explicit_reopen(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                                       auto: bool) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    record = env.run()
    ops.review(env.config, env.store, record.id, verdict="changes_requested", comments="Fix demo", by="cli")
    record = env.store.load(record.id)
    project.prepare = [PrepareSpec('{python} -c "print(1)"')]
    root = Path(record.meta["worktree"])
    pending = prepare.interruption_path(root)

    class Interrupted(BaseException):
        pass

    def killed(*args: object, **kwargs: object) -> None:
        (root / "demo.txt").write_bytes(b"unfinished")
        raise Interrupted

    with monkeypatch.context() as mp, pytest.raises(Interrupted):
        mp.setattr(prepare.runner, "run_check", killed)
        pipeline.drive_task(env.config, record)
    # Simulate a hard kill, which also skips the driver's final cleanup.
    record.update(pid=os.getpid())
    env.config.limits.auto_recover_driver = int(auto)
    assert recovery.reconcile(env.config, env.store, ignore_pid=os.getpid()) == [record.id]
    record = env.store.load(record.id)
    if not auto:
        assert record.state == State.FAILED and record.events.read({"state"})[-1]["reason"] == "driver_died"
        pipeline.reopen_task(record)
    project.prepare = []
    assert pending.is_file()
    pipeline.drive_task(env.config, record)
    assert record.state == State.FAILED and record.meta["review_pending"]
    assert record.events.read({"state"})[-1]["reason"] == "prepare_interrupted"
    assert record.events.read({"error"})[-1]["paths"] == ["demo.txt"]
    assert pending.is_file() and len(env.history()) == 1
    if auto:
        pipeline.reopen_task(record, by="auto")
        pipeline.drive_task(env.config, record)
        assert pending.is_file() and record.state == State.FAILED and len(env.history()) == 1
    pipeline.reopen_task(record, by="api")
    assert not pending.exists() and record.meta["resume_mode"] == "rework"
    pipeline.drive_task(env.config, record)
    assert record.state == State.AWAITING_REVIEW and (root / "demo.txt").read_bytes() == b"unfinished"
    assert "Fix demo" in env.history()[1]["stdin"]


@pytest.mark.parametrize("resume", [None, "restart", "verify", "rework"])
@pytest.mark.parametrize("change", ["prepare", "sandbox"])
def test_approval_at_driver_start(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                  resume: str | None, change: str) -> None:
    from orch import onboarding

    env = pipeline_env
    monkeypatch.setenv("ORCH_HOME", str(env.root))
    onboarding.record_approval(env.config, env.config.project("demo"))
    record = pipeline.start_task(env.config, env.spec, env.store)
    project = env.config.project("demo")
    if resume:
        wt = pipeline.create_worktree(project.repo, project.worktree_root, record.id, project.base_branch)
        record.update(worktree=str(wt.path), branch=wt.branch, base_commit=wt.base_commit, round=1, resume_mode=resume)
        if resume == "rework":
            comments = record.dir / "comments.md"
            comments.write_text("Fix demo", encoding="utf-8")
            record.update(review_comments_path=str(comments), review_pending=True)
        if resume == "verify":
            # Verification can be queued without a session after a worker switch.
            (wt.path / "answer.txt").write_text("fixed\n", encoding="utf-8")
    data = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    data["projects"]["demo"][change] = ([{"cmd": '{python} -c "print(1)"'}] if change == "prepare"
                                         else "danger-full-access")
    env.config.path.write_text(yaml.safe_dump(data), encoding="utf-8")
    changed = load_config(env.config.path)
    for config in (env.config, changed):
        with pytest.raises(ConfigError, match=f"commands_not_approved.*{change}"):
            pipeline.start_task(config, env.spec, env.store)
    with pytest.raises(ConfigError, match=f"commands_not_approved.*{change}"):
        pipeline.drive_task(changed, record)
    assert record.events.read({"error"})[-1]["reason"] == "commands_not_approved"
    assert not (env.root / "history.jsonl").exists()
    assert project.worktree_root.exists() == bool(resume)
    assert record.state == State.FAILED
    assert onboarding.review(changed.path, "demo").apply()
    record = pipeline.reopen_task(env.store.load(record.id))
    assert record.state == State.QUEUED and record.meta["resume_mode"] == resume
    pipeline.drive_task(changed, record)
    assert record.state == State.AWAITING_REVIEW and not record.meta.get("resume_mode")
    assert record.round == (2 if resume else 1)
    assert Path(record.meta["worktree"]).is_dir()
    if resume:
        assert Path(record.meta["worktree"]) == wt.path
    if resume == "verify":
        assert not record.events.read({"agent_turn"})
    else:
        assert len(record.events.read({"agent_turn"})) == 1
        if resume == "rework":
            assert "Fix demo" in env.history()[0]["stdin"]
    if change == "prepare":
        assert record.events.read({"prepare"})[-1]["ok"]


def test_non_home_command_edit(pipeline_env: PipelineEnv) -> None:
    env = pipeline_env
    data = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    data["projects"]["demo"]["checks"] = [{"name": "types", "cmd": env.command}]
    env.config.path.write_text(yaml.safe_dump(data), encoding="utf-8")
    env.config = load_config(env.config.path)
    assert env.run().state == State.AWAITING_REVIEW
