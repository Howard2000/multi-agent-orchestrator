"""Offline Codex CLI double, launched through a real .cmd wrapper on Windows."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid


def emit(event: dict) -> None:
    print(json.dumps(event, ensure_ascii=False), flush=True)


def app_server() -> int:
    mode = os.environ.get("FAKE_CODEX_APP_MODE", "ok")
    if path := os.environ.get("FAKE_CODEX_APP_PID"):
        Path(path).write_text(str(os.getpid()), encoding="utf-8")
    if mode == "exit":
        return 1

    def read(method: str) -> dict:
        request = json.loads(sys.stdin.readline())
        assert request["method"] == method
        if path := os.environ.get("FAKE_CODEX_APP_LOG"):
            with Path(path).open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(request) + "\n")
        return request

    init = read("initialize")
    assert all(init["params"]["clientInfo"][key] for key in ("name", "version"))
    emit({"id": init["id"], "result": {"userAgent": "demo"}})
    assert "id" not in read("initialized")
    query = read("account/rateLimits/read")
    emit({"method": "demo/notification", "params": {}})
    print("demo-private-detail", file=sys.stderr, flush=True)
    if mode == "hang":
        time.sleep(60)
    elif mode == "error":
        emit({"id": query["id"], "error": {"message": "demo-private-detail"}})
    elif mode == "garbage":
        print("demo-private-detail", flush=True)
    else:
        limits = json.loads(os.environ.get("FAKE_CODEX_RATE_LIMITS", "null"))
        if mode == "after-start" and not Path(os.environ["FAKE_CODEX_HISTORY"]).exists():
            limits = None
        emit({"id": query["id"], "result": {"rateLimits": limits, "account": "demo-private-detail"}})
    assert sys.stdin.read() == ""
    if mode == "exit-after-reply":
        return 1
    if mode == "hang-after-reply":
        time.sleep(60)
    return 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    argv = sys.argv[1:]
    if ((required := os.environ.get("FAKE_CODEX_REQUIRE_ENV"))
            and os.environ.get(required) != os.environ.get("FAKE_CODEX_REQUIRE_VALUE")):
        print(f"required environment variable {required} was not set", file=sys.stderr)
        return 97
    if argv == ["app-server"]:
        return app_server()
    if argv == ["--version"]:
        print("codex-cli 0.167.0\nfake build details")
        return 0
    if argv and argv[0] == "sandbox":
        assert argv[1:2] == ["-c"] and argv[2].startswith("sandbox_mode=")
        assert argv[3] == "--"
        if len(argv) == 5 and Path(argv[4]).name.lower() in {"whoami", "whoami.exe"}:
            if os.environ.get("FAKE_CODEX_PREFLIGHT_FAIL"):
                print("Sandbox users missing or incompatible", file=sys.stderr)
                return 1
            print("fake-sandbox-user")
            return 0
        if os.environ.get("FAKE_CODEX_SANDBOX_FAIL"):
            print("fake sandbox build blocked", file=sys.stderr)
            return 1
        if os.environ.get("FAKE_CODEX_DENY_TEMP") and not Path(
            os.environ.get("TEMP", ".")
        ).resolve().is_relative_to(Path.cwd()):
            print("fake sandbox cannot write inherited TEMP", file=sys.stderr)
            return 1
        return subprocess.call(argv[4:])
    assert argv[0] == "exec" and argv[-1] == "-"
    remaining = argv[1:]
    resume = remaining[0] == "resume"
    if resume:
        remaining = remaining[1:]
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument("-m", required=True)
    parser.add_argument("-c", action="append", default=[])
    parser.add_argument("-o", type=Path, required=True)
    parser.add_argument("--cd", type=Path)
    parser.add_argument("positionals", nargs="+")
    args = parser.parse_args(remaining)
    assert len(args.positionals) == (2 if resume else 1)
    assert args.positionals[-1] == "-"
    assert all("=" in setting for setting in args.c)
    assert not resume or args.cd is None
    if args.cd is not None:
        assert args.cd.resolve() == Path.cwd()
    session = args.positionals[0] if resume else str(uuid.uuid4())
    prompt = sys.stdin.buffer.read().decode("utf-8")
    log = {"argv": argv, "stdin": prompt, "cwd": str(Path.cwd()), "pid": os.getpid(),
           "env": {key: os.environ.get(key) for key in ("TEMP", "TMP")}}
    if os.environ.get("FAKE_CODEX_WRITE_TEMP"):
        (Path(os.environ["TEMP"]) / "worker-temp.txt").write_text("temporary", encoding="utf-8")

    def save_log() -> None:
        if destination := os.environ.get("FAKE_CODEX_LOG"):
            Path(destination).write_text(json.dumps(log, ensure_ascii=False), encoding="utf-8")

    save_log()
    mode = os.environ.get("FAKE_CODEX_MODE", "ok")
    if sequence := os.environ.get("FAKE_CODEX_SEQUENCE"):
        counter = Path(os.environ["FAKE_CODEX_COUNTER"])
        call = int(counter.read_text(encoding="utf-8")) if counter.exists() else 0
        modes = sequence.split(",")
        mode = modes[min(call, len(modes) - 1)]
        counter.write_text(str(call + 1), encoding="utf-8")
    if history := os.environ.get("FAKE_CODEX_HISTORY"):
        with Path(history).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(log, ensure_ascii=False) + "\n")
    if mode in {"broken", "fixed", "forbidden"}:
        target = Path("protected.txt" if mode == "forbidden" else "answer.txt")
        target.write_text("fixed\n" if mode == "fixed" else "broken\n", encoding="utf-8")
        emit({"type": "item.completed", "item": {
            "type": "file_change", "changes": [{"path": str(target)}],
        }})
    if os.environ.get("FAKE_CODEX_VALIDATION"):
        Path("build.obj").write_text("artifact", encoding="utf-8")
        for command in (f'"{sys.executable}" build.py', f'"{sys.executable}" check.py'):
            emit({"type": "item.completed", "item": {
                "type": "command_execution", "command": command, "exit_code": 0,
            }})
    if mode in {"review-edit", "review-edit-timeout"}:
        Path("answer.txt").write_bytes(b"fixed\n\n")
    elif mode == "review-add":
        Path("extra.txt").write_text("added by reviewer", encoding="utf-8")
    elif mode == "review-commit":
        # Move HEAD without changing the diff against the task base.
        subprocess.run(["git", "commit", "--allow-empty", "-m", "demo review"], check=True)
    if mode in {"review-timeout", "review-edit-timeout"}:
        time.sleep(60)
    if mode == "garbage":
        print('not JSON\n{"type":\n[]', flush=True)
    if mode != "unavailable_without_session":
        emit({"type": "thread.started", "thread_id": session})
    print("fake stderr: diagnostic", file=sys.stderr, flush=True)
    if mode == "slow":
        time.sleep(1)
    if mode in {"sandbox_error", "sandbox_stderr"}:
        if mode == "sandbox_error":
            emit({"type": "error", "message": "Setup helper exited with status 1"})
        else:
            print("Sandbox users missing or incompatible", file=sys.stderr, flush=True)
        time.sleep(60)
        return 1

    def complete(**counts: int) -> None:
        # Like Codex, report the session total even when a round is retried.
        path = args.o.parent / "fake-usage.json"
        sessions = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        total = sessions.setdefault(session, {})
        for key, value in counts.items():
            total[key] = total.get(key, 0) + value
        path.write_text(json.dumps(sessions), encoding="utf-8")
        emit({"type": "turn.completed", "usage": total})

    if mode in {"unavailable", "unavailable_without_session"}:
        complete(input_tokens=5, cached_input_tokens=1, output_tokens=2)
        for _ in range(6):
            emit({"type": "error", "message": "Reconnecting... 1/5 (Selected model is at capacity...)"})
        time.sleep(60)
        return 1
    quota_state = args.o.parent / "quota-session"
    if mode in {"quota", "quota_streak", "quota_once", "quota_then_other", "quota_failed_event"}:
        if mode == "quota_once" and quota_state.exists():
            assert resume and quota_state.read_text(encoding="utf-8") == session
        else:
            if mode == "quota_once":
                quota_state.write_text(session, encoding="utf-8")
            message = os.environ.get("FAKE_CODEX_QUOTA_MESSAGE", "Reconnecting... 1/5 (429 Too Many Requests)")
            if mode == "quota_failed_event":
                emit({"type": "turn.failed", "error": {"message": message}})
                return 0
            count = int(os.environ.get("FAKE_CODEX_QUOTA_COUNT", "2" if mode == "quota_streak" else "1"))
            for _ in range(count):
                emit({"type": "error", "message": message})
            if mode == "quota_streak":
                time.sleep(60)
            if mode == "quota_then_other":
                emit({"type": "error", "message": "file not found"})
            return 1
    if mode == "fail":
        emit({"type": "turn.failed", "error": {"message": "Fake turn failed"}})
        return 1
    if mode == "hang":
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        log["child_pid"] = child.pid
        save_log()
        time.sleep(60)
        return 0
    emit({"type": "item.completed", "item": {
        "id": "item_0", "type": "error",
        "message": "Codex is ignoring 1 unrecognized configuration setting. disable_response_storage",
    }})
    emit({"type": "turn.started"})
    emit({"type": "item.completed", "item": {
        "id": "item_1", "type": "command_execution", "command": "echo fake",
        "exit_code": 0, "status": "completed",
    }})
    message = prompt[:40]
    if mode == "review-invalid" or (mode == "review-retry" and not resume):
        message = '{"verdict": "invalid"}'
    elif mode == "review-changes":
        message = json.dumps({"verdict": "changes_requested", "comments": "Add a test.", "notes": ""})
    elif mode.startswith("review-"):
        message = json.dumps({"verdict": "pass", "comments": "", "notes": "Looks good."})
    emit({"type": "item.completed", "item": {
        "id": "item_2", "type": "agent_message", "text": message,
    }})
    if mode == "garbage":
        print('{"truncated":', flush=True)
    complete(input_tokens=101, cached_input_tokens=11, cache_write_input_tokens=7,
             output_tokens=13, reasoning_output_tokens=3)
    args.o.write_text(message, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
