import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

import pytest

from orch.config import PLANNER_DISALLOWED_TOOLS, ClaudeCodeConfig, Profile
from orch.proc import ProcResult
from orch.workers import WorkerTurn
from orch.workers.claude_code import ClaudeCodeWorker, EventParser, build_args
from test_codex import assert_dead


PROFILE = Profile("test", "sonnet", "medium", "claude")


@pytest.fixture
def claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ClaudeCodeWorker:
    script = Path(__file__).with_name("fake_claude.py").resolve()
    if os.name == "nt":
        wrapper = tmp_path / "fake claude.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        wrapper = tmp_path / "fake-claude"
        wrapper.write_text(f'#!{sys.executable}\n' + script.read_text(encoding="utf-8"), encoding="utf-8")
        wrapper.chmod(0o755)
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ok")
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "received.json"))
    return ClaudeCodeWorker(ClaudeCodeConfig("claude", str(wrapper), ["--no-session-persistence"]))


def invoke(claude: ClaudeCodeWorker, tmp_path: Path, **kwargs: Any) -> WorkerTurn:
    return claude.run_turn(PROFILE, kwargs.pop("prompt", "Hello worker"), cwd=tmp_path,
                           sandbox="workspace-write", out_dir=tmp_path / "rounds", round=2, **kwargs)


def received(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "received.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("session", [None, "resume-session"])
def test_args_and_result(claude: ClaudeCodeWorker, tmp_path: Path, session: str | None) -> None:
    prompt = '你好 & | < > "quoted"\nsecond line\n' + "long prompt " * 10
    events: list[dict] = []
    turn = invoke(claude, tmp_path, prompt=prompt, resume_session=session, on_event=events.append)
    assert turn.ok and turn.exit_code == 0 and turn.session_id
    if session:
        assert turn.session_id == session
    assert turn.final_message == prompt[:40] and turn.errors == []
    assert (turn.tokens_in, turn.tokens_cached_in, turn.tokens_out, turn.tokens_reasoning_out) == (119, 11, 13, 0)
    assert turn.cost_usd == 0.0123 and turn.duration_s > 0
    log = received(tmp_path)
    assert log["stdin"] == prompt and Path(log["cwd"]) == tmp_path
    assert log["argv"] == ["-p", "--output-format", "stream-json", "--verbose", "--model", "sonnet",
                           "--permission-mode", "acceptEdits", "--no-session-persistence"] + (
                               ["--resume", session] if session else [])
    assert {"kind": "message", "text": "Working on it"} in events
    assert {"kind": "command", "cmd": "echo fake", "exit": None} in events
    for name in ("Edit", "Write", "MultiEdit"):
        assert {"kind": "file_change", "paths": [name + ".txt"]} in events
    assert {event["kind"] for event in events} == {"session", "message", "command", "file_change", "usage"}
    usage = next(event for event in events if event["kind"] == "usage")
    assert usage["tokens_in"] == 119 and usage["cost_usd"] == turn.cost_usd
    assert (tmp_path / "rounds/r2.final.md").read_text(encoding="utf-8") == turn.final_message
    assert '"type": "result"' in (tmp_path / "rounds/r2.claude.jsonl").read_text(encoding="utf-8")
    assert "fake Claude stderr" in (tmp_path / "rounds/r2.claude.stderr.txt").read_text(encoding="utf-8")


def test_fail_and_env(claude: ClaudeCodeWorker, tmp_path: Path) -> None:
    assert invoke(claude, tmp_path).ok
    turn = invoke(claude, tmp_path, env={"FAKE_CLAUDE_MODE": "fail"})
    assert not turn.ok and turn.exit_code == 1
    assert turn.errors == ["Fake Claude failed"] and turn.final_message == "Fake Claude failed"
    # The inherited log variable and executable environment survive the override.
    assert received(tmp_path)["stdin"] == "Hello worker"


def test_config_environment(claude: ClaudeCodeWorker, tmp_path: Path) -> None:
    claude.config.env.update(FAKE_CLAUDE_REQUIRE_ENV="CLAUDE_CONFIG_DIR",
                             FAKE_CLAUDE_REQUIRE_VALUE=str(tmp_path / "claude-home"),
                             CLAUDE_CONFIG_DIR=str(tmp_path / "claude-home"))
    assert invoke(claude, tmp_path).ok
    assert claude.version() == "2.1.0 (Claude Code)"


def test_garbage(claude: ClaudeCodeWorker, tmp_path: Path) -> None:
    turn = invoke(claude, tmp_path, env={"FAKE_CLAUDE_MODE": "garbage"})
    assert turn.ok and not turn.errors and turn.final_message == "Hello worker"
    assert "not JSON" in (tmp_path / "rounds/r2.claude.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize("cancel", [False, True])
def test_cancellation(claude: ClaudeCodeWorker, tmp_path: Path, cancel: bool) -> None:
    assert invoke(claude, tmp_path).final_message
    (tmp_path / "received.json").unlink()
    abort = threading.Event()
    seen = threading.Event()

    def cancel_when_ready() -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                if "child_pid" in received(tmp_path):
                    seen.set()
                    break
            except (FileNotFoundError, ValueError):
                pass
            time.sleep(0.02)
        abort.set()

    thread = threading.Thread(target=cancel_when_ready) if cancel else None
    if thread:
        thread.start()
    try:
        turn = invoke(claude, tmp_path, env={"FAKE_CLAUDE_MODE": "hang"},
                      timeout_s=8 if cancel else 2, abort=abort)
    finally:
        if thread:
            thread.join()
    assert not turn.ok and turn.aborted is cancel and turn.timed_out is (not cancel)
    assert turn.final_message == "" and turn.duration_s < 10
    assert (tmp_path / "rounds/r2.final.md").read_text(encoding="utf-8") == ""
    if cancel:
        assert seen.is_set()
    log = received(tmp_path)
    assert_dead(log["pid"])
    assert_dead(log["child_pid"])


@pytest.mark.parametrize("sandbox", ["read-only", "workspace-write", "danger-full-access"])
def test_permission_args(claude: ClaudeCodeWorker, sandbox: str) -> None:
    claude.config.permission_mode = "bypassPermissions"
    claude.config.common_args.extend(["--permission-mode", "acceptEdits"])
    common = ["--no-session-persistence", "--permission-mode", "acceptEdits"]
    permissions = ([*common, "--permission-mode", "default", "--allowedTools", "Read", "Grep", "Glob",
                    "--disallowedTools", *PLANNER_DISALLOWED_TOOLS]
                   if sandbox == "read-only" else ["--permission-mode", "bypassPermissions", *common])
    assert build_args(claude.config, PROFILE, "session", sandbox=sandbox) == [
        claude.config.executable, "-p", "--output-format", "stream-json", "--verbose",
        "--model", "sonnet", *permissions, "--resume", "session",
    ]


def test_version_and_sandbox(claude: ClaudeCodeWorker, tmp_path: Path) -> None:
    assert claude.version() == "2.1.0 (Claude Code)"
    assert not claude.supports_sandbox_exec()
    assert claude.supports_read_only()
    assert claude.reports_cost()
    with pytest.raises(NotImplementedError):
        claude.sandbox_exec([], cwd=tmp_path, sandbox="workspace-write", env=None,
                            timeout_s=1, log_path=tmp_path / "sandbox.log")
    claude.config.executable = str(tmp_path / "missing-program")
    assert claude.version() is None


@pytest.mark.parametrize("line", [
    "", "not JSON", "null", "[]", '{"type":', '{"type": []}', '{"type":"future"}',
    '{"type":"assistant","message":null}', '{"type":"assistant","message":{"content":{}}}',
    '{"type":"assistant","message":{"content":[null,{}, {"type":"tool_use","input":null}]}}',
    '{"type":"assistant","message":{"content":[{"type":"tool_use","name":[],"input":{}}]}}',
    '{"type":"result","subtype":null}',
    '{"type":"system","subtype":"init","session_id":[]}',
])
def test_malformed(line: str) -> None:
    assert EventParser().feed(line) == []


@pytest.mark.parametrize("subtype,is_error", [("success", True), ("error_max_turns", False)])
def test_zero_exit_error(claude: ClaudeCodeWorker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                         subtype: str, is_error: bool) -> None:
    def stream(args: list[str], **kwargs: Any) -> ProcResult:
        kwargs["on_stdout_line"](json.dumps({"type": "result", "subtype": subtype,
                                            "is_error": is_error, "errors": ["reported error"]}))
        return ProcResult(0, False, False, 0.1)

    monkeypatch.setattr("orch.workers.claude_code.run_streaming", stream)
    turn = invoke(claude, tmp_path)
    assert not turn.ok and turn.errors == ["reported error"]


def test_missing_result(claude: ClaudeCodeWorker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("orch.workers.claude_code.run_streaming", lambda *args, **kwargs:
                        ProcResult(0, False, False, 0.1))
    turn = invoke(claude, tmp_path)
    assert not turn.ok and "without a result" in turn.errors[0]


def test_usage_defensive_and_result_session() -> None:
    parser = EventParser()
    events = parser.feed('\ufeff' + json.dumps({"type": "result", "subtype": "success",
        "result": "done", "session_id": "result-only-session", "total_cost_usd": float("nan"),
        "usage": {"input_tokens": "100", "cache_read_input_tokens": -2,
                  "cache_creation_input_tokens": True, "output_tokens": []}}))
    assert parser.session_id == "result-only-session" and parser.final_message == "done"
    assert parser.tokens_in == parser.tokens_cached_in == parser.tokens_out == 0
    assert parser.cost_usd is None and events[0]["kind"] == "session"


def test_worker_defaults(claude: ClaudeCodeWorker) -> None:
    args = build_args(claude.config, Profile("default", worker="claude"))
    assert "--model" not in args and "--effort" not in args
    assert "--output-format" in args and "stream-json" in args
