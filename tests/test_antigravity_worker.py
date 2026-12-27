import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

import pytest

from orch.config import AntigravityConfig, Profile
from orch.proc import ProcResult
from orch.workers import WorkerTurn
from orch.workers.antigravity import AntigravityWorker, EventParser, build_args
from test_codex import assert_dead


PROFILE = Profile("test", "gemini-4-neon-high", "high", "agy")


@pytest.fixture
def agy_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AntigravityWorker:
    script = Path(__file__).with_name("fake_agy.py").resolve()
    if os.name == "nt":
        wrapper = tmp_path / "fake agy.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        wrapper = tmp_path / "fake-agy"
        wrapper.write_text(f'#!{sys.executable}\n' + script.read_text(encoding="utf-8"), encoding="utf-8")
        wrapper.chmod(0o755)
    monkeypatch.setenv("FAKE_AGY_MODE", "ok")
    monkeypatch.setenv("FAKE_AGY_LOG", str(tmp_path / "received.json"))
    return AntigravityWorker(AntigravityConfig("agy", str(wrapper), ["--extra-flag"]))


def invoke(worker: AntigravityWorker, tmp_path: Path, *, round: int = 2, **kwargs: Any) -> WorkerTurn:
    return worker.run_turn(PROFILE, kwargs.pop("prompt", "Hello worker"), cwd=tmp_path,
                           sandbox=kwargs.pop("sandbox", "workspace-write"), out_dir=tmp_path / "rounds",
                           round=round, **kwargs)


def received(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "received.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("session", [None, "resume-session"])
def test_args_result_and_per_turn_tokens(agy_worker: AntigravityWorker, tmp_path: Path, session: str | None) -> None:
    prompt = '你好 & | < > "quoted"\nsecond line\n' + "long prompt " * 10
    events: list[dict] = []
    turn = invoke(agy_worker, tmp_path, prompt=prompt, resume_session=session, on_event=events.append)
    assert turn.ok and turn.exit_code == 0 and turn.session_id
    if session:
        assert turn.session_id == session
    assert turn.final_message == prompt[:40] and turn.errors == []
    # Step usages: non_cached = 100+20+30 = 150, cache_read = 40+10+10 = 60, out = 10+5+7 = 22, think = 5+2+3 = 10
    # tokens_in = non_cached + cache_read = 210 so billable (tokens_in - tokens_cached_in + tokens_out) = 172.
    assert (turn.tokens_in, turn.tokens_cached_in, turn.tokens_out, turn.tokens_reasoning_out) == (210, 60, 22, 10)
    assert (turn.tokens_in - turn.tokens_cached_in + turn.tokens_out) == 172
    assert turn.duration_s > 0

    log = received(tmp_path)
    assert log["prompt"] == prompt and Path(log["cwd"]) == tmp_path
    assert log["argv"] == [
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--disable-slash-commands",
        "--mode", "accept-edits",
        "--model", "gemini-4-neon-high",
        "--effort", "high",
        "--sandbox",
        "--extra-flag",
    ] + (["--conversation", session] if session else [])
    assert {"kind": "message", "text": "Working on it"} in events
    assert {"kind": "command", "cmd": "echo fake", "exit": 0} in events
    assert {"kind": "file_change", "paths": ["a.txt"]} in events
    assert {"kind": "file_change", "paths": ["b.txt"]} in events
    assert (tmp_path / "rounds/r2.final.md").read_text(encoding="utf-8") == turn.final_message
    assert '"event": "result"' in (tmp_path / "rounds/r2.agy.jsonl").read_text(encoding="utf-8")
    assert "fake agy stderr" in (tmp_path / "rounds/r2.agy.stderr.txt").read_text(encoding="utf-8")


def test_cache_heavy_billable_tokens_never_negative(agy_worker: AntigravityWorker, tmp_path: Path) -> None:
    turn = invoke(agy_worker, tmp_path, resume_session="prev", env={"FAKE_AGY_MODE": "cache-heavy"})
    assert turn.ok
    assert (turn.tokens_in, turn.tokens_cached_in, turn.tokens_out, turn.tokens_reasoning_out) == (5050, 5000, 10, 5)
    assert turn.tokens_in - turn.tokens_cached_in + turn.tokens_out == 60


def test_fail_quota_unavailable_and_env(agy_worker: AntigravityWorker, tmp_path: Path) -> None:
    turn = invoke(agy_worker, tmp_path, env={"FAKE_AGY_MODE": "fail"})
    assert not turn.ok and turn.exit_code == 1 and not turn.quota and not turn.unavailable
    assert turn.errors == ["Fake Agy failed"]

    quota_turn = invoke(agy_worker, tmp_path, env={"FAKE_AGY_MODE": "quota"})
    assert not quota_turn.ok and quota_turn.quota
    assert quota_turn.quota_message == "Quota exceeded. Try again in 30s"
    assert quota_turn.quota_reset_at is not None

    unavail_turn = invoke(agy_worker, tmp_path, env={"FAKE_AGY_MODE": "unavailable"})
    assert not unavail_turn.ok and unavail_turn.unavailable and not unavail_turn.quota
    assert unavail_turn.unavailable_message == "Model is currently at capacity"


def test_config_environment(agy_worker: AntigravityWorker, tmp_path: Path) -> None:
    agy_worker.config.env.update(
        FAKE_AGY_REQUIRE_ENV="AGY_TEST_HOME",
        FAKE_AGY_REQUIRE_VALUE=str(tmp_path / "agy-home"),
        AGY_TEST_HOME=str(tmp_path / "agy-home"),
    )
    assert invoke(agy_worker, tmp_path).ok
    assert agy_worker.version() == "1.5.28"


def test_garbage(agy_worker: AntigravityWorker, tmp_path: Path) -> None:
    turn = invoke(agy_worker, tmp_path, env={"FAKE_AGY_MODE": "garbage"})
    assert turn.ok and not turn.errors and turn.final_message == "Hello worker"
    assert "not JSON" in (tmp_path / "rounds/r2.agy.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize("cancel", [False, True])
def test_cancellation(agy_worker: AntigravityWorker, tmp_path: Path, cancel: bool) -> None:
    assert invoke(agy_worker, tmp_path).final_message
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
        turn = invoke(agy_worker, tmp_path, env={"FAKE_AGY_MODE": "hang"},
                      timeout_s=8 if cancel else 2, abort=abort)
    finally:
        if thread:
            thread.join()
    assert not turn.ok and turn.aborted is cancel and turn.timed_out is (not cancel)
    assert turn.final_message == "" and turn.duration_s < 10
    if cancel:
        assert seen.is_set()
    log = received(tmp_path)
    assert_dead(log["pid"])
    assert_dead(log["child_pid"])


def test_version_and_sandbox(agy_worker: AntigravityWorker, tmp_path: Path) -> None:
    assert agy_worker.version() == "1.5.28"
    assert not agy_worker.supports_sandbox_exec()
    assert not agy_worker.supports_read_only()
    assert not agy_worker.reports_cost()
    with pytest.raises(NotImplementedError):
        agy_worker.sandbox_exec([], cwd=tmp_path, sandbox="workspace-write", env=None,
                                timeout_s=1, log_path=tmp_path / "sandbox.log")
    agy_worker.config.executable = str(tmp_path / "missing-program")
    assert agy_worker.version() is None


@pytest.mark.parametrize("line", [
    "", "not JSON", "null", "[]", '{"event":', '{"event": []}', '{"event":"future"}',
    '{"event":"step_update","step_update":null}',
    '{"event":"step_update","step_update":{"step_index":"bad","state":"DONE","step_type":"tool","tool_info":null}}',
    '{"event":"result","result":null}',
])
def test_malformed(line: str) -> None:
    assert EventParser().feed(line) == []


def test_zero_exit_error_and_missing_result(agy_worker: AntigravityWorker, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    def stream_err(args: list[str], **kwargs: Any) -> ProcResult:
        kwargs["on_stdout_line"](json.dumps({
            "event": "result",
            "result": {"conversation_id": "s1", "status": "ERROR", "error": "reported error"},
        }))
        return ProcResult(0, False, False, 0.1)

    monkeypatch.setattr("orch.workers.antigravity.run_streaming", stream_err)
    turn = invoke(agy_worker, tmp_path)
    assert not turn.ok and turn.errors == ["reported error"]

    monkeypatch.setattr("orch.workers.antigravity.run_streaming", lambda *args, **kwargs:
                        ProcResult(0, False, False, 0.1))
    missing = invoke(agy_worker, tmp_path)
    assert not missing.ok and "without a result" in missing.errors[0]


def test_resume_without_step_usage_uses_prior_delta_and_fallback(
    agy_worker: AntigravityWorker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rounds = tmp_path / "rounds"
    rounds.mkdir(parents=True)
    (rounds / "r1.agy.jsonl").write_text(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": "c1", "status": "SUCCESS", "response": "first", "num_turns": 1,
            "usage": {"input_tokens": 1000, "cache_read_tokens": 400, "output_tokens": 50, "thinking_tokens": 20},
        },
    }) + "\n", encoding="utf-8")

    def stream_r2(args: list[str], **kwargs: Any) -> ProcResult:
        kwargs["on_stdout_line"](json.dumps({
            "event": "result",
            "result": {
                "conversation_id": "c1", "status": "SUCCESS", "response": "second", "num_turns": 2,
                "usage": {"input_tokens": 1600, "cache_read_tokens": 900, "output_tokens": 80, "thinking_tokens": 30},
            },
        }))
        return ProcResult(0, False, False, 0.1)

    monkeypatch.setattr("orch.workers.antigravity.run_streaming", stream_r2)
    turn = invoke(agy_worker, tmp_path, resume_session="c1")
    assert turn.ok
    # Delta: non_cached = 1600-1000 = 600, cache_read = 900-400 = 500 -> tokens_in = 1100, out = 30, think = 10.
    assert (turn.tokens_in, turn.tokens_cached_in, turn.tokens_out, turn.tokens_reasoning_out) == (1100, 500, 30, 10)
    assert turn.tokens_in - turn.tokens_cached_in + turn.tokens_out == 630

    # Without prior round log, falls back to reported result.usage rather than returning 0.
    turn_no_prior = invoke(agy_worker, tmp_path, resume_session="c-missing")
    assert (turn_no_prior.tokens_in, turn_no_prior.tokens_cached_in, turn_no_prior.tokens_out) == (2500, 900, 80)


def test_same_round_retry_uses_previous_attempt_cumulative_usage(
    agy_worker: AntigravityWorker, tmp_path: Path,
) -> None:
    rounds = tmp_path / "rounds"
    first = invoke(agy_worker, tmp_path, env={
        "FAKE_AGY_MODE": "quota",
        "FAKE_AGY_CUMULATIVE_USAGE": '{"input_tokens": 1000, "output_tokens": 200}',
    })
    assert first.quota and first.session_id
    assert (first.tokens_in, first.tokens_out) == (1000, 200)
    first_log = rounds / "r2.agy.jsonl"
    original = first_log.read_bytes()

    retry = invoke(agy_worker, tmp_path, resume_session=first.session_id, env={
        "FAKE_AGY_MODE": "cumulative",
        "FAKE_AGY_CUMULATIVE_USAGE": '{"input_tokens": 1500, "output_tokens": 300}',
    })
    assert retry.ok and retry.session_id == first.session_id
    assert (retry.tokens_in, retry.tokens_out) == (500, 100)
    assert first_log.read_bytes() == original
    assert (rounds / "r2.2.agy.jsonl").is_file()

    later = invoke(agy_worker, tmp_path, round=3, resume_session=first.session_id, env={
        "FAKE_AGY_MODE": "cumulative",
        "FAKE_AGY_CUMULATIVE_USAGE": '{"input_tokens": 1700, "output_tokens": 350}',
    })
    assert later.ok
    assert (later.tokens_in, later.tokens_out) == (200, 50)


def test_sandbox_modes_affect_args(agy_worker: AntigravityWorker, tmp_path: Path) -> None:
    turn_ro = invoke(agy_worker, tmp_path, sandbox="read-only")
    assert turn_ro.ok
    argv_ro = received(tmp_path)["argv"]
    assert argv_ro[argv_ro.index("--mode") + 1] == "plan"
    assert "--sandbox" in argv_ro
    assert "--disable-slash-commands" not in argv_ro

    turn_full = invoke(agy_worker, tmp_path, sandbox="danger-full-access")
    assert turn_full.ok
    argv_full = received(tmp_path)["argv"]
    assert argv_full[argv_full.index("--mode") + 1] == "accept-edits"
    assert "--sandbox" not in argv_full
    assert "--disable-slash-commands" in argv_full


@pytest.mark.parametrize("profile", [Profile("default"), Profile("demo", "demo"), Profile("demo", effort="low")])
def test_optional_args(profile: Profile) -> None:
    args = build_args(AntigravityConfig("antigravity"), profile)
    assert ("--model" in args) == bool(profile.model)
    assert ("--effort" in args) == bool(profile.effort)
    assert args.count("stream-json") == 2 and "--sandbox" in args
