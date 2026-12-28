from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any
import uuid

import psutil
import pytest

from orch.codex import CodexTurn, EventParser, build_args, run_turn
from orch.config import CodexConfig, Profile, QuotaLimits
from orch.quota import Credits, QuotaPause, QuotaWindow, RemainingQuota
from orch.proc import ProcError, ProcResult, kill_tree, run_streaming
from orch.workers import WorkerTurn
from orch.workers.codex import CodexWorker, session_file


PROFILE = Profile("test", "fake-model", "high")


@pytest.mark.parametrize(("offset", "found"), [(-1, True), (0, True), (-2, False), (2, False)])
def test_session_file_date_window(tmp_path: Path, offset: int, found: bool) -> None:
    around = datetime(2026, 12, 15, 5, 2, 1).astimezone()
    day = around + timedelta(days=offset)
    path = tmp_path / "sessions" / f"{day:%Y/%m/%d}" / f"rollout-{day:%Y-%m-%dT%H-%M-%S}-session-1.jsonl"
    path.parent.mkdir(parents=True)
    path.touch()
    assert session_file(tmp_path, "session-1", [around]) == (path if found else None)


@pytest.mark.parametrize("session", ["session*", "session/id", "..", "session..id"])
def test_session_file_rejects_invalid_ids(tmp_path: Path, session: str) -> None:
    assert session_file(tmp_path, session, []) is None


def test_session_file_cache_rechecks_paths_and_misses(tmp_path: Path) -> None:
    around = datetime(2026, 12, 15)
    assert session_file(tmp_path, "session", [around]) is None
    path = tmp_path / "sessions/2026/12/15/rollout-2026-12-15T00-00-00-session.jsonl"
    path.parent.mkdir(parents=True)
    path.touch()
    assert session_file(tmp_path, "session", [around]) == path
    assert session_file(tmp_path, "session", [around + timedelta(days=30)]) == path
    path.unlink()
    assert session_file(tmp_path, "session", [around]) is None


def test_session_file_caps_window_and_sorts_matches(tmp_path: Path) -> None:
    around = [datetime(2026, 12, 1), datetime(2026, 12, 15)]
    for day in (6, 7):
        directory = tmp_path / "sessions" / "2026" / "12" / f"{day:02d}"
        directory.mkdir(parents=True)
        for hour in (12, 10):
            (directory / f"rollout-2026-12-{day:02d}T{hour}-00-00-session.jsonl").touch()
    expected = tmp_path / "sessions/2026/12/07/rollout-2026-12-07T10-00-00-session.jsonl"
    assert session_file(tmp_path, "session", around) == expected


def test_compatibility_alias() -> None:
    assert CodexTurn is WorkerTurn


def test_worker_version(codex: CodexConfig, tmp_path: Path) -> None:
    worker = CodexWorker(codex)
    codex.env.update(FAKE_CODEX_REQUIRE_ENV="CODEX_HOME",
                     FAKE_CODEX_REQUIRE_VALUE=str(tmp_path / "codex-home"),
                     CODEX_HOME=str(tmp_path / "codex-home"))
    assert worker.name == "codex" and worker.type == "codex"
    assert worker.version() == "codex-cli 0.167.0"
    codex.wrapper = tmp_path / "missing-wrapper"
    assert worker.version() is None


def test_worker_env(codex: CodexConfig, tmp_path: Path) -> None:
    turn = CodexWorker(codex).run_turn(
        PROFILE, "Hello", cwd=tmp_path, sandbox="workspace-write", out_dir=tmp_path / "rounds",
        round=1, env={"FAKE_CODEX_MODE": "fail"},
    )
    assert not turn.ok and turn.errors == ["Fake turn failed"] and turn.cost_usd is None
    assert received(tmp_path)["stdin"] == "Hello"


def test_unavailable_stops_turn(codex: CodexConfig, tmp_path: Path,
                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_MODE", "unavailable")
    abort = threading.Event()
    turn = invoke(codex, tmp_path, timeout_s=15, abort=abort)
    assert turn.duration_s < 5
    assert turn.unavailable and not turn.ok and not turn.timed_out and not turn.aborted
    assert "Selected model is at capacity" in turn.unavailable_message
    assert not abort.is_set()


@pytest.mark.parametrize("mode", ["quota", "quota_failed_event", "quota_then_other"])
def test_quota_last_error(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv("FAKE_CODEX_MODE", mode)
    message = "Reconnecting... 1/5 (429 Too Many Requests; try again in 5 min)"
    monkeypatch.setenv("FAKE_CODEX_QUOTA_MESSAGE", message)
    before = datetime.now().astimezone()
    turn = invoke(codex, tmp_path, timeout_s=10)
    assert not turn.ok and not turn.unavailable and not turn.timed_out and not turn.aborted
    if mode == "quota_then_other":
        assert not turn.quota and turn.quota_message is None and turn.quota_reset_at is None
    else:
        assert turn.quota and turn.quota_message == message
        assert before + timedelta(minutes=5) <= turn.quota_reset_at <= datetime.now().astimezone() + timedelta(minutes=5)


@pytest.mark.parametrize(("builtins", "message", "matched"), [
    (True, "rate limit reached", True), (True, "vendor credits used", True),
    (False, "rate limit reached", False), (False, "vendor credits used", True),
])
def test_custom_quota_patterns(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                               builtins: bool, message: str, matched: bool) -> None:
    codex.quota_patterns = ["VENDOR CREDITS USED"]
    codex.quota_builtin_patterns = builtins
    monkeypatch.setenv("FAKE_CODEX_MODE", "quota")
    monkeypatch.setenv("FAKE_CODEX_QUOTA_MESSAGE", message)
    assert invoke(codex, tmp_path, timeout_s=10).quota is matched


def test_quota_streak_aborts(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_MODE", "quota_streak")
    monkeypatch.setenv("FAKE_CODEX_QUOTA_COUNT", "3")
    codex.quota_after = 3
    codex.unavailable_after = 1
    turn = invoke(codex, tmp_path, timeout_s=10)
    assert turn.quota and not turn.ok and not turn.unavailable and not turn.timed_out and not turn.aborted
    assert len(turn.errors) == 3


def test_user_abort_takes_priority(codex: CodexConfig, tmp_path: Path,
                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_MODE", "unavailable")
    abort = threading.Event()
    errors = []

    def on_event(event: dict) -> None:
        if event["kind"] == "error":
            errors.append(event)
            if len(errors) == codex.unavailable_after:
                abort.set()

    turn = invoke(codex, tmp_path, timeout_s=15, abort=abort, on_event=on_event)
    assert turn.aborted and not turn.unavailable and not turn.timed_out


@pytest.mark.parametrize(("mode", "message"), [
    ("sandbox_error", "Setup helper exited with status 1"),
    ("sandbox_stderr", "Sandbox users missing or incompatible"),
])
def test_sandbox_error_stops_turn(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                  mode: str, message: str) -> None:
    monkeypatch.setenv("FAKE_CODEX_MODE", mode)
    abort = threading.Event()
    turn = invoke(codex, tmp_path, timeout_s=15, abort=abort)
    assert turn.duration_s < 5
    assert turn.sandbox_broken and turn.sandbox_error == message and message in turn.errors
    assert not turn.ok and not turn.aborted and not turn.timed_out and not turn.unavailable
    assert not abort.is_set()


def test_user_abort_takes_priority_over_sandbox_error(codex: CodexConfig, tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_MODE", "sandbox_error")
    abort = threading.Event()

    def on_event(event: dict) -> None:
        if event["kind"] == "error":
            abort.set()

    turn = invoke(codex, tmp_path, timeout_s=15, abort=abort, on_event=on_event)
    assert turn.aborted and not turn.sandbox_broken and not turn.unavailable


def test_sandbox_exec(codex: CodexConfig, tmp_path: Path) -> None:
    worker = CodexWorker(codex)
    codex.env.update(FAKE_CODEX_REQUIRE_ENV="CODEX_HOME",
                     FAKE_CODEX_REQUIRE_VALUE=str(tmp_path / "codex-home"),
                     CODEX_HOME=str(tmp_path / "codex-home"))
    assert worker.supports_sandbox_exec()
    assert worker.supports_read_only()
    assert not worker.reports_cost()
    script = tmp_path / "sandbox command.py"
    script.write_text(
        "import os, sys\nfrom pathlib import Path\n"
        "print('stdout: ' + str(Path.cwd()))\n"
        "print('stderr: ' + os.environ['SANDBOX_TEST'], file=sys.stderr)\n"
        "assert 'FAKE_CODEX_LOG' in os.environ\n"
        "sys.exit(3)\n", encoding="utf-8",
    )
    log_path = tmp_path / "logs" / "sandbox.log"
    result = worker.sandbox_exec([sys.executable, str(script)], cwd=tmp_path,
                                 sandbox="workspace-write", env={"SANDBOX_TEST": "override"},
                                 timeout_s=5, log_path=log_path)
    assert result.exit_code == 3 and not result.timed_out and not result.aborted
    log = log_path.read_text(encoding="utf-8")
    assert "stdout: " + str(tmp_path) in log and "stderr: override" in log
    assert result.duration_s > 0


def test_sandbox_timeout(codex: CodexConfig, tmp_path: Path) -> None:
    script = tmp_path / "hang.py"
    script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    result = CodexWorker(codex).sandbox_exec(
        [sys.executable, str(script)], cwd=tmp_path, sandbox="read-only", env=None,
        timeout_s=0.5, log_path=tmp_path / "sandbox.log",
    )
    assert result.timed_out and result.duration_s < 10


@pytest.fixture
def codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CodexConfig:
    script = Path(__file__).with_name("fake_codex.py").resolve()
    monkeypatch.setenv("FAKE_CODEX_MODE", "ok")
    monkeypatch.setenv("FAKE_CODEX_LOG", str(tmp_path / "received.json"))
    if os.name == "nt":
        wrapper = tmp_path / "fake.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
        return CodexConfig(wrapper, ["--json"])
    # Keep the same tests usable on POSIX without requiring a shell wrapper.
    wrapper = tmp_path / "fake-codex"
    wrapper.write_text(f'#!{sys.executable}\n' + script.read_text(encoding="utf-8"), encoding="utf-8")
    wrapper.chmod(0o755)
    return CodexConfig(wrapper, ["--json"])


def invoke(codex: CodexConfig, tmp_path: Path, **kwargs: Any) -> CodexTurn:
    return run_turn(codex, PROFILE, str(kwargs.pop("prompt", "Hello worker")),
                    cwd=tmp_path, sandbox="workspace-write", out_dir=tmp_path / "rounds",
                    round=2, **kwargs)


def received(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "received.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("session", [None, "resume-session"])
def test_build_args_exact(tmp_path: Path, session: str | None) -> None:
    config = CodexConfig(tmp_path / "wrapper.cmd", ["--json", "--skip-git-repo-check"])
    final = tmp_path / "output dir" / "final.md"
    expected = [str(config.wrapper), "exec"] + (["resume"] if session else [])
    expected += ["--json", "--skip-git-repo-check", "-m", "fake-model", "-c",
                 "model_reasoning_effort=high", "-c", "sandbox_mode=read-only", "-o", str(final)]
    expected += [session, "-"] if session else ["--cd", str(tmp_path), "-"]
    assert build_args(config, PROFILE, sandbox="read-only", final_path=final,
                      cwd=tmp_path, resume_session=session) == expected


def test_ok(codex: CodexConfig, tmp_path: Path) -> None:
    prompt = '你好 & | < > "quoted"\nsecond line\n' + "long prompt " * 10
    events: list[dict] = []
    turn = invoke(codex, tmp_path, prompt=prompt, on_event=events.append)
    assert turn.ok and turn.exit_code == 0
    assert turn.session_id and str(uuid.UUID(turn.session_id)) == turn.session_id
    assert turn.final_message == prompt[:40]
    assert (turn.tokens_in, turn.tokens_cached_in, turn.tokens_out, turn.tokens_reasoning_out) == (101, 11, 13, 3)
    assert turn.errors == [] and not turn.timed_out and not turn.aborted
    assert turn.duration_s > 0
    log = received(tmp_path)
    assert log["stdin"] == prompt  # Also proves no BOM and no cmd metacharacter expansion.
    assert log["argv"][-1] == "-" and prompt not in log["argv"]
    assert Path(log["cwd"]) == tmp_path
    assert {event["kind"] for event in events} >= {"command", "message", "session", "usage"}
    assert {"kind": "command", "cmd": "echo fake", "exit": 0} in events
    raw = (tmp_path / "rounds/r2.codex.jsonl").read_text(encoding="utf-8")
    assert "unrecognized configuration setting" in raw
    assert len(raw.splitlines()) == 6
    assert "fake stderr" in (tmp_path / "rounds/r2.codex.stderr.txt").read_text(encoding="utf-8")


def test_resume(codex: CodexConfig, tmp_path: Path) -> None:
    codex.env.update(FAKE_CODEX_REQUIRE_ENV="CODEX_HOME",
                     FAKE_CODEX_REQUIRE_VALUE=str(tmp_path / "codex-home"),
                     CODEX_HOME=str(tmp_path / "codex-home"))
    sid = str(uuid.uuid4())
    turn = invoke(codex, tmp_path, resume_session=sid)
    assert turn.ok and turn.session_id == sid
    argv = received(tmp_path)["argv"]
    assert argv[:2] == ["exec", "resume"] and argv[-2:] == [sid, "-"]
    assert "--cd" not in argv and "-s" not in argv


def test_config_environment_and_call_environment_precedence(
    codex: CodexConfig, tmp_path: Path,
) -> None:
    configured_temp = tmp_path / "configured-temp"
    called_temp = tmp_path / "called-temp"
    codex.env.update(FAKE_CODEX_REQUIRE_ENV="CODEX_HOME",
                     FAKE_CODEX_REQUIRE_VALUE=str(tmp_path / "codex-home"),
                     CODEX_HOME=str(tmp_path / "codex-home"), TEMP=str(configured_temp))
    turn = invoke(codex, tmp_path, env={"TEMP": str(called_temp)})
    assert turn.ok and Path(received(tmp_path)["env"]["TEMP"]) == called_temp


def test_fail_and_stale_final(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert invoke(codex, tmp_path).final_message
    monkeypatch.setenv("FAKE_CODEX_MODE", "fail")
    turn = invoke(codex, tmp_path)
    assert not turn.ok and turn.exit_code == 1
    assert turn.errors == ["Fake turn failed"]
    assert turn.final_message == "" and turn.tokens_in == 0


def assert_dead(pid: int) -> None:
    try:
        process = psutil.Process(pid)
        process.wait(timeout=3)
    except psutil.NoSuchProcess:
        return
    except psutil.TimeoutExpired:
        kill_tree(pid)
        pytest.fail(f"Child process {pid} survived cancellation")
    assert not process.is_running() or process.status() == psutil.STATUS_ZOMBIE


def test_remaining_quota(codex: CodexConfig, tmp_path: Path, capsys: pytest.CaptureFixture[str],
                         caplog: pytest.LogCaptureFixture) -> None:
    log = tmp_path / "requests.jsonl"
    pid = tmp_path / "server.pid"
    codex.env.update(FAKE_CODEX_APP_LOG=str(log), FAKE_CODEX_APP_PID=str(pid),
                     FAKE_CODEX_REQUIRE_ENV="DEMO", FAKE_CODEX_REQUIRE_VALUE="toy", DEMO="toy",
                     FAKE_CODEX_RATE_LIMITS=json.dumps({
                         "primary": {"usedPercent": 43, "windowDurationMins": 180, "resetsAt": 1800000000},
                         "secondary": {"usedPercent": None, "resetsAt": None},
                         "credits": {"hasCredits": True, "unlimited": False, "balance": "3.25"},
                         "account": "demo-private-detail",
                     }))
    quota = CodexWorker(codex).remaining_quota()
    assert quota == RemainingQuota((
        QuotaWindow("primary", 43, 180, datetime.fromtimestamp(1800000000).astimezone()),
        QuotaWindow("secondary", None, None, None),
    ), Credits(True, False, "3.25"))
    requests = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [item["method"] for item in requests] == ["initialize", "initialized", "account/rateLimits/read"]
    assert requests[0]["id"] != requests[-1]["id"]
    assert_dead(int(pid.read_text(encoding="utf-8")))
    assert "demo-private-detail" not in caplog.text + str(capsys.readouterr()) + repr(quota)
    assert all(b"demo-private-detail" not in file.read_bytes() for file in tmp_path.rglob("*")
               if file.is_file() and file != codex.wrapper)


@pytest.mark.parametrize("limits,expected", [
    ({"primary": None, "credits": None}, RemainingQuota(())),
    ({"credits": {"balance": None}}, RemainingQuota((), Credits(None, None, None))),
    ({"secondary": {"usedPercent": 0}}, RemainingQuota((QuotaWindow("secondary", 0, None, None),))),
    ({"demo": 7}, None), (None, None),
])
def test_partial_quota(codex: CodexConfig, limits: dict | None, expected: RemainingQuota | None) -> None:
    codex.env["FAKE_CODEX_RATE_LIMITS"] = json.dumps(limits)
    assert CodexWorker(codex).remaining_quota() == expected


@pytest.mark.parametrize("mode", ["error", "exit", "garbage", "hang"])
def test_app_server_failure(codex: CodexConfig, tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch,
                            capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture) -> None:
    pid = tmp_path / "server.pid"
    codex.env.update(FAKE_CODEX_APP_MODE=mode, FAKE_CODEX_APP_PID=str(pid))
    monkeypatch.setattr("orch.workers.codex._QUOTA_TIMEOUT_S", 2)
    started = time.monotonic()
    assert CodexWorker(codex).remaining_quota() is None
    assert time.monotonic() - started < 10
    assert_dead(int(pid.read_text(encoding="utf-8")))
    assert "demo-private-detail" not in caplog.text + str(capsys.readouterr())


@pytest.mark.parametrize("mode", ["exit-after-reply", "hang-after-reply"])
def test_quota_survives_server_shutdown_failure(codex: CodexConfig, tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    pid = tmp_path / "server.pid"
    reset = int(time.time()) + 900
    codex.env.update(FAKE_CODEX_APP_MODE=mode, FAKE_CODEX_APP_PID=str(pid),
                     FAKE_CODEX_RATE_LIMITS=json.dumps({
                         "primary": {"usedPercent": 100, "windowDurationMins": 240, "resetsAt": reset},
                     }))
    monkeypatch.setattr("orch.workers.codex._QUOTA_TIMEOUT_S", 2)
    started = time.monotonic()
    quota = CodexWorker(codex).remaining_quota()
    assert time.monotonic() - started < 10
    assert_dead(int(pid.read_text(encoding="utf-8")))
    assert quota == RemainingQuota((QuotaWindow("primary", 100, 240, datetime.fromtimestamp(reset).astimezone()),))


@pytest.mark.parametrize("mode", ["ok", "quota_failed_event"])
def test_quota_monitor_finishes_after_turn_exit(codex: CodexConfig, tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    message = "429 Too Many Requests. Resets at 2099-04-06T08:00:00Z"
    codex.env.update(FAKE_CODEX_MODE=mode, FAKE_CODEX_QUOTA_MESSAGE=message)

    def stream(args: list[str], **kwargs: Any) -> ProcResult:
        result = run_streaming(args, **kwargs)
        assert result.exit_code == 0 and not result.aborted
        stop = kwargs["abort"]
        stop.pause = QuotaPause(datetime.now().astimezone() + timedelta(days=3), "late pause")
        stop.set()
        return result

    monkeypatch.setattr("orch.workers.codex.run_streaming", stream)
    turn = invoke(codex, tmp_path, timeout_s=10)
    assert not turn.unavailable and not turn.aborted and not turn.quota_window_full
    if mode == "ok":
        assert turn.ok and not turn.quota and turn.quota_reset_at is None
        assert turn.final_message == "Hello worker"
    else:
        assert not turn.ok and turn.quota and turn.quota_message == message
        assert turn.quota_reset_at == datetime.fromisoformat("2099-04-06T08:00:00+00:00")


@pytest.mark.parametrize("used,allow", [(100, False), (100, True), (88, False)])
def test_in_turn_quota(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                       used: int, allow: bool) -> None:
    monkeypatch.setattr("orch.workers.codex._QUOTA_INTERVAL_S", 0.15)
    pid = tmp_path / "server.pid"
    reset = int(time.time()) + 900
    stop = used == 100 and not allow
    codex.use_credits = allow
    codex.quota_limits = QuotaLimits(short=80)
    codex.env.update(FAKE_CODEX_MODE="hang" if stop else "slow", FAKE_CODEX_APP_PID=str(pid),
                     FAKE_CODEX_RATE_LIMITS=json.dumps({
                         "primary": {"usedPercent": used, "windowDurationMins": 240, "resetsAt": reset},
                     }))
    turn = invoke(codex, tmp_path, timeout_s=10)
    assert turn.ok != stop and turn.quota == stop and not turn.aborted and not turn.unavailable
    assert pid.exists() != allow
    if stop:
        assert turn.session_id and turn.quota_reset_at == datetime.fromtimestamp(reset).astimezone()
        assert "100%" in (turn.quota_message or "")
        assert_dead(int(pid.read_text(encoding="utf-8")))
    for file in (tmp_path / "rounds").iterdir():
        assert "demo-private-detail" not in file.read_text(encoding="utf-8")


@pytest.mark.parametrize("during_turn", [False, True])
def test_abort_quota_check(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                           during_turn: bool) -> None:
    pid = tmp_path / "server.pid"
    codex.env.update(FAKE_CODEX_APP_MODE="hang", FAKE_CODEX_APP_PID=str(pid), FAKE_CODEX_MODE="hang")
    monkeypatch.setattr("orch.workers.codex._QUOTA_INTERVAL_S", 0.15)
    abort = threading.Event()

    def cancel() -> None:
        deadline = time.monotonic() + 6
        while not pid.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.1)
        abort.set()

    thread = threading.Thread(target=cancel)
    thread.start()
    started = time.monotonic()
    try:
        if during_turn:
            turn = invoke(codex, tmp_path, timeout_s=12, abort=abort)
            assert turn.aborted and not turn.quota
        else:
            assert CodexWorker(codex).remaining_quota(abort=abort) is None
    finally:
        thread.join()
    assert time.monotonic() - started < 10
    assert_dead(int(pid.read_text(encoding="utf-8")))


def test_timeout_kills_tree(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_MODE", "hang")
    started = time.monotonic()
    turn = invoke(codex, tmp_path, timeout_s=2)
    assert time.monotonic() - started < 10
    assert turn.timed_out and not turn.aborted and not turn.ok
    assert turn.final_message == ""
    log = received(tmp_path)
    assert_dead(log["child_pid"])
    assert_dead(log["pid"])


def test_abort_kills_tree(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_MODE", "hang")
    abort = threading.Event()
    child_seen = threading.Event()

    def cancel() -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                if "child_pid" in received(tmp_path):
                    child_seen.set()
                    break
            except (FileNotFoundError, ValueError):
                pass
            time.sleep(0.02)
        abort.set()

    thread = threading.Thread(target=cancel)
    thread.start()
    try:
        turn = invoke(codex, tmp_path, abort=abort, timeout_s=8)
    finally:
        thread.join()
    assert child_seen.is_set()
    assert turn.aborted and not turn.timed_out and not turn.ok
    assert_dead(received(tmp_path)["child_pid"])


def test_garbage(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_MODE", "garbage")
    turn = invoke(codex, tmp_path)
    assert turn.ok and turn.errors == [] and turn.final_message == "Hello worker"
    assert "not JSON" in (tmp_path / "rounds/r2.codex.jsonl").read_text(encoding="utf-8")


def test_prompt_stdin_required(codex: CodexConfig, tmp_path: Path) -> None:
    codex.prompt_via_stdin = False
    with pytest.raises(ValueError, match="prompt_via_stdin"):
        invoke(codex, tmp_path)
    assert not (tmp_path / "received.json").exists()


@pytest.mark.parametrize("event_type", ["turn.failed", "error"])
def test_zero_exit_status_and_turn_totals(
    codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event_type: str,
) -> None:
    def stream(args: list[str], **kwargs: Any) -> ProcResult:
        feed = kwargs["on_stdout_line"]
        for _ in range(2):
            feed(json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": 10, "cached_input_tokens": 2,
                "output_tokens": 4, "reasoning_output_tokens": 1,
            }}) + "\n")
        feed(json.dumps({"type": event_type, "error": {"message": "reported error"}}) + "\n")
        feed(json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": "intermediate message",
        }}) + "\n")
        Path(args[args.index("-o") + 1]).write_text("\ufeffFinal from file", encoding="utf-8")
        return ProcResult(0, False, False, 0.1)

    monkeypatch.setattr("orch.workers.codex.run_streaming", stream)
    turn = invoke(codex, tmp_path)
    assert turn.ok is (event_type != "turn.failed")
    assert turn.errors == ["reported error"]
    assert turn.final_message == "Final from file"
    assert (turn.tokens_in, turn.tokens_cached_in, turn.tokens_out, turn.tokens_reasoning_out) == (10, 2, 4, 1)


def test_parser_keeps_last_usage() -> None:
    parser = EventParser()
    event = {"type": "turn.completed", "usage": {
        "input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 4, "reasoning_output_tokens": 1,
    }}
    for _ in range(2):
        assert parser.feed(json.dumps(event)) == {"kind": "usage", "tokens_in": 10,
            "tokens_cached_in": 2, "tokens_out": 4, "tokens_reasoning_out": 1}
    assert (parser.tokens_in, parser.tokens_cached_in, parser.tokens_out, parser.tokens_reasoning_out) == (10, 2, 4, 1)


def attempt(
    codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    number: int, *totals: tuple[int, int, int, int],
    session: str = "demo", resume: str | None = "demo",
) -> tuple[int, int, int, int]:
    """Stream session totals, or simulate a timeout before completion if there are none."""
    def stream(args: list[str], **kwargs: Any) -> ProcResult:
        feed = kwargs["on_stdout_line"]
        feed(json.dumps({"type": "thread.started", "thread_id": session}) + "\n")
        for inputs, cached, outputs, reasoning in totals:
            feed(json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": inputs, "cached_input_tokens": cached,
                "output_tokens": outputs, "reasoning_output_tokens": reasoning,
            }}) + "\n")
        return ProcResult(0 if totals else None, not totals, False, 0.1)

    monkeypatch.setattr("orch.workers.codex.run_streaming", stream)
    turn = run_turn(codex, PROFILE, "demo", cwd=tmp_path, sandbox="workspace-write",
                    out_dir=tmp_path / "rounds", round=number, resume_session=resume)
    return turn.tokens_in, turn.tokens_cached_in, turn.tokens_out, turn.tokens_reasoning_out


def test_resumed_session_totals(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rounds = [
        attempt(codex, tmp_path, monkeypatch, 1, (150000, 10000, 4011, 200), resume=None),
        attempt(codex, tmp_path, monkeypatch, 2, (153000, 12000, 4667, 250)),
        attempt(codex, tmp_path, monkeypatch, 3, (155000, 13000, 5379, 300)),
    ]
    assert [i - c + o for i, c, o, _ in rounds] == [144011, 1656, 1712]
    assert rounds[1:] == [(3000, 2000, 656, 50), (2000, 1000, 712, 50)]


@pytest.mark.parametrize("completed", [True, False])
def test_repeated_attempt(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                          completed: bool) -> None:
    attempt(codex, tmp_path, monkeypatch, 1, (10, 2, 4, 1), resume=None)
    totals = [(15, 3, 6, 2), (20, 4, 8, 3)] if completed else []
    first = attempt(codex, tmp_path, monkeypatch, 2, *totals)
    assert first == ((10, 2, 4, 2) if completed else (0, 0, 0, 0))
    path = tmp_path / "rounds/r2.codex.jsonl"
    original = path.read_bytes()
    retry = attempt(codex, tmp_path, monkeypatch, 2, (25, 5, 10, 4))
    assert path.read_bytes() == original and path.with_name("r2.2.codex.jsonl").is_file()
    assert retry == ((5, 1, 2, 1) if completed else (15, 3, 6, 3))
    assert attempt(codex, tmp_path, monkeypatch, 3, (30, 6, 12, 5)) == (5, 1, 2, 1)


def test_prior_total_skips_other_sessions_and_later_rounds(
    codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempt(codex, tmp_path, monkeypatch, 9, (10, 2, 4, 1), resume=None)
    attempt(codex, tmp_path, monkeypatch, 10, (20, 4, 8, 2))
    attempt(codex, tmp_path, monkeypatch, 11, (25, 5, 9, 2), session="other", resume=None)
    attempt(codex, tmp_path, monkeypatch, 13, (40, 8, 16, 4))
    assert attempt(codex, tmp_path, monkeypatch, 12, (30, 6, 12, 3)) == (10, 2, 4, 1)


def test_interrupted_round(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = attempt(codex, tmp_path, monkeypatch, 1, (10, 2, 4, 1), resume=None)
    killed = attempt(codex, tmp_path, monkeypatch, 2)
    last = attempt(codex, tmp_path, monkeypatch, 3, (30, 6, 12, 3))
    assert killed == (0, 0, 0, 0)
    assert tuple(map(sum, zip(first, killed, last))) == (30, 6, 12, 3)


@pytest.mark.parametrize("prior,session,total", [
    (None, "demo", (20, 4, 8, 2)),
    ("other", "demo", (20, 4, 8, 2)),
    ("demo", "other", (20, 4, 8, 2)),
    ("demo", "demo", (20, 4, 8, 0)),  # Only reasoning restarted.
])
def test_use_reported_total(codex: CodexConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                            prior: str | None, session: str, total: tuple[int, int, int, int]) -> None:
    if prior:
        attempt(codex, tmp_path, monkeypatch, 1, (10, 2, 4, 1), session=prior, resume=None)
    assert attempt(codex, tmp_path, monkeypatch, 2, total, session=session) == total


@pytest.mark.parametrize("line", [
    "", "   ", "not json", '{"type":', "[]", "null", "1", '"string"', "{}",
    '{"type": []}', '{"type":"thread.started","thread_id":42}',
    '{"type":"item.completed","item":null}', '{"type":"item.completed","item":[]}',
    '{"type":"item.completed","item":{"type":"agent_message","text":{}}}',
    '{"type":"item.completed","item":{"type":"command_execution","command":[]}}',
    '{"type":"item.completed","item":{"type":"file_change","changes":null}}',
    '{"type":"turn.completed","usage":[]}', '{"type":"error","message":{}}',
    '{"type":"item.completed","item":{"type":[]}}',
])
def test_parser_malformed(line: str) -> None:
    assert EventParser().feed(line) is None


@pytest.mark.parametrize("kind", ["item.started", "item.updated"])
@pytest.mark.parametrize("item_type", ["command_execution", "file_change", "agent_message", "error"])
def test_parser_incomplete_items_ignored(kind: str, item_type: str) -> None:
    assert EventParser().feed(json.dumps({"type": kind, "item": {
        "type": item_type, "command": "cmd", "changes": [{"path": "a"}], "text": "text", "message": "error",
    }})) is None


def test_parser_events() -> None:
    parser = EventParser()
    assert parser.feed('\ufeff{"type":"thread.started","thread_id":"sid"}') == {"kind": "session", "session": "sid"}
    assert parser.session_id == "sid"
    assert parser.feed('{"type":"future.event"}') == {"kind": "other", "raw_type": "future.event"}
    assert parser.feed('{"type":"item.completed","item":{"type":"reasoning"}}') == {"kind": "other", "raw_type": "reasoning"}
    assert parser.feed('{"type":"item.completed","item":{"type":"agent_message","text":"你好"}}') == {"kind": "message", "text": "你好"}
    assert parser.last_agent_message == "你好"
    assert parser.feed(json.dumps({"type": "item.completed", "item": {
        "type": "file_change", "changes": [{"path": "src/a.py", "kind": "update"}, None, {"path": 7}],
    }})) == {"kind": "file_change", "paths": ["src/a.py"]}
    assert parser.feed('{"type":"item.completed","item":{"type":"command_execution","command":"cmd","exit_code":"bad"}}') == {"kind": "command", "cmd": "cmd", "exit": None}


def test_parser_errors_and_warnings() -> None:
    parser = EventParser()
    warning = "Codex is ignoring 1 unrecognized configuration setting. ..."
    assert parser.feed(json.dumps({"type": "item.completed", "item": {"type": "error", "message": warning}})) is None
    assert parser.errors == []
    for event in [
        {"type": "item.completed", "item": {"type": "error", "message": "item error"}},
        {"type": "error", "message": "event error"},
        {"type": "error", "error": {"message": "nested error"}},
        {"type": "turn.failed", "error": {"message": "failed turn"}},
    ]:
        assert parser.feed(json.dumps(event))["kind"] == "error"
    assert parser.errors == ["item error", "event error", "nested error", "failed turn"]
    assert parser.turn_failed
    assert parser.feed('{"type":"turn.failed","error":[]}') == {"kind": "error", "msg": "Codex turn failed"}


@pytest.mark.parametrize("progress", [
    {"type": "turn.completed", "usage": {}},
    {"type": "item.completed", "item": {"type": "command_execution", "command": "echo ok"}},
    {"type": "item.completed", "item": {"type": "file_change", "changes": []}},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
])
def test_progress_resets_unavailable_streak(progress: dict) -> None:
    parser = EventParser()
    errors = [
        {"type": "error", "message": "RECONNECTING... 1/5"},
        {"type": "item.completed", "item": {"type": "error", "message": "At CaPaCiTy"}},
        {"type": "turn.failed", "error": {"message": "At capacity again"}},
    ]
    for error in errors:
        parser.feed(json.dumps(error))
    assert parser.unavailable_streak == 3 and parser.last_unavailable_message == "At capacity again"
    parser.feed(json.dumps(progress))
    assert parser.unavailable_streak == 0
    parser.feed(json.dumps(errors[0]))
    assert parser.unavailable_streak == 1
    parser.feed('{"type":"error","message":"unrelated"}')
    assert parser.unavailable_streak == 0

    quota = '{"type":"error","message":"Reconnecting... 1/5 (429)"}'
    parser.feed(quota)
    parser.feed(quota)
    assert parser.quota_streak == 2 and parser.unavailable_streak == 0
    parser.feed(json.dumps(progress))
    assert parser.quota_streak == 0
    parser.feed(quota)
    assert parser.quota_streak == 1
    parser.feed('{"type":"error","message":"unrelated"}')
    assert parser.quota_streak == 0


def test_parser_ignores_quota_text_from_commands_and_agent_messages() -> None:
    parser = EventParser()
    for item in [{"type": "command_execution", "command": "echo 429", "aggregated_output": "quota exhausted"},
                 {"type": "agent_message", "text": "quota exhausted"}]:
        parser.feed(json.dumps({"type": "item.completed", "item": item}))
    assert parser.quota_streak == 0 and not parser.errors


def test_parser_bad_usage_fields() -> None:
    parser = EventParser()
    assert parser.feed(json.dumps({"type": "turn.completed", "usage": {
        "input_tokens": "100", "cached_input_tokens": -2, "output_tokens": True, "reasoning_output_tokens": [],
    }})) == {"kind": "usage", "tokens_in": 0, "tokens_cached_in": 0, "tokens_out": 0, "tokens_reasoning_out": 0}


def test_streaming_encoding_env_stderr_and_eof(tmp_path: Path) -> None:
    lines: list[str] = []
    code = ("import os, sys; data = sys.stdin.buffer.read(); "
            "assert data == '你好'.encode('utf-8'); "
            "sys.stdout.buffer.write(b'line\\r\\ninvalid: \\xff\\nlast'); "
            "sys.stderr.write(os.environ['STREAM_TEST'])")
    result = run_streaming([sys.executable, "-c", code], cwd=tmp_path, stdin_text="你好",
                           timeout_s=5, on_stdout_line=lines.append,
                           stderr_path=tmp_path / "stderr.txt", env={**os.environ, "STREAM_TEST": "diagnostic"})
    assert result.exit_code == 0 and not result.timed_out and not result.aborted
    assert lines == ["line\r\n", "invalid: \ufffd\n", "last"]
    assert (tmp_path / "stderr.txt").read_text(encoding="utf-8") == "diagnostic"


def test_timeout_while_stdin_blocked(tmp_path: Path) -> None:
    result = run_streaming([sys.executable, "-c", "import time; time.sleep(60)"],
                           cwd=tmp_path, stdin_text="x" * 1_000_000, timeout_s=0.5)
    assert result.timed_out and result.duration_s < 10


def test_callback_failure_stops_process(tmp_path: Path) -> None:
    def fail(line: str) -> None:
        raise RuntimeError("callback failed")

    with pytest.raises(ProcError, match="callback failed"):
        run_streaming([sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)"],
                      cwd=tmp_path, stdin_text=None, timeout_s=5, on_stdout_line=fail)


def test_launch_error(tmp_path: Path) -> None:
    with pytest.raises(ProcError, match="missing-program"):
        run_streaming([str(tmp_path / "missing-program")], cwd=tmp_path, stdin_text=None, timeout_s=1)


@pytest.mark.skipif(os.name != "nt", reason="Windows preserves orphan parent PIDs")
@pytest.mark.parametrize("discovery", ["immediate", "remembered", "missed"])
def test_detached_descendant_inherits_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, discovery: str,
) -> None:
    script = tmp_path / "detach.py"
    script.write_text('''import os
from pathlib import Path
import subprocess
import sys
import time

options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS}
           if os.name == "nt" else {"start_new_session": True})
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=subprocess.DEVNULL, **options,
)
Path("detached.pid").write_text(str(child.pid), encoding="utf-8")
if "--wait-for-observation" in sys.argv:
    deadline = time.monotonic() + 4
    while not Path("observed").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
''', encoding="utf-8")
    started = time.monotonic()
    if discovery == "missed":
        # Exercise the bounded join even if discovery cannot see the helper.
        monkeypatch.setattr(psutil.Process, "children", lambda *args, **kwargs: [])
    if discovery in ("missed", "remembered"):
        monkeypatch.setattr(psutil, "process_iter", lambda *args, **kwargs: iter(()))
    if discovery == "remembered":
        original_children = psutil.Process.children

        def observe(process: psutil.Process, recursive: bool = False) -> list[psutil.Process]:
            children = original_children(process, recursive=recursive)
            pid_file = tmp_path / "detached.pid"
            if pid_file.exists():
                pid = pid_file.read_text(encoding="utf-8")
                if pid and any(child.pid == int(pid) for child in children):
                    (tmp_path / "observed").touch()
            return children

        monkeypatch.setattr(psutil.Process, "children", observe)
    try:
        # Launch the interpreter directly: the Windows venv redirector would
        # introduce an additional short-lived intermediary into this fixture.
        args = [sys._base_executable, str(script)]
        if discovery == "remembered":
            args.append("--wait-for-observation")
        result = run_streaming(args, cwd=tmp_path,
                               stdin_text=None, timeout_s=5)
        assert time.monotonic() - started < 10
        assert result.exit_code == 0 and not result.timed_out
        assert result.pipe_left_open is (discovery == "missed")
        if discovery == "remembered":
            assert (tmp_path / "observed").exists()
        if discovery == "missed":
            readers = [thread for thread in threading.enumerate() if thread.name == "proc-stdout"]
            assert readers and all(thread.daemon for thread in readers)
            assert result.duration_s >= 5
        else:
            assert_dead(int((tmp_path / "detached.pid").read_text(encoding="utf-8")))
    finally:
        if (tmp_path / "detached.pid").exists():
            kill_tree(int((tmp_path / "detached.pid").read_text(encoding="utf-8")))


@pytest.mark.parametrize("common_args", [[], ["--json"], ["--json", "--json"]])
@pytest.mark.parametrize("profile", [Profile("default"), Profile("demo", "demo"), Profile("demo", effort="high")])
def test_optional_args(tmp_path: Path, common_args: list[str], profile: Profile) -> None:
    config = CodexConfig(Path("codex"), common_args)
    for session in (None, "demo"):
        args = build_args(config, profile, sandbox="read-only", final_path=tmp_path / "final", cwd=tmp_path,
                          resume_session=session)
        assert args.count("--json") == 1
        assert ("-m" in args) == bool(profile.model)
        assert any(arg.startswith("model_reasoning_effort=") for arg in args) == bool(profile.effort)
        assert "default" not in args and "None" not in args
