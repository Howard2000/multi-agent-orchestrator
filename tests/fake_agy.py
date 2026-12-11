"""Offline Antigravity CLI (`agy`) double, usable through a Windows .cmd wrapper."""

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


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    if ((required := os.environ.get("FAKE_AGY_REQUIRE_ENV"))
            and os.environ.get(required) != os.environ.get("FAKE_AGY_REQUIRE_VALUE")):
        print(f"required environment variable {required} was not set", file=sys.stderr)
        return 97
    if sys.argv[1:] == ["--version"]:
        print("1.5.28")
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument("--input-format", choices=["stream-json"], required=True)
    parser.add_argument("--output-format", choices=["stream-json"], required=True)
    parser.add_argument("--disable-slash-commands", action="store_true")
    parser.add_argument("--mode")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--sandbox", action="store_true")
    parser.add_argument("--conversation")
    args, _ = parser.parse_known_args()

    raw_stdin = sys.stdin.buffer.read().decode("utf-8")
    messages = [json.loads(line) for line in raw_stdin.splitlines() if line.strip()]
    prompt = messages[0]["message"]["content"] if messages else ""
    log = {
        "argv": sys.argv[1:],
        "stdin": raw_stdin,
        "prompt": prompt,
        "cwd": str(Path.cwd()),
        "pid": os.getpid(),
    }

    def save_log() -> None:
        if destination := os.environ.get("FAKE_AGY_LOG"):
            Path(destination).write_text(json.dumps(log, ensure_ascii=False), encoding="utf-8")

    save_log()
    mode = os.environ.get("FAKE_AGY_MODE", "ok")
    session = args.conversation or str(uuid.uuid4())
    emit({"event": "init", "conversation_id": session, "init": {"cwd": str(Path.cwd()), "tools": ["run_command", "write_to_file"]}})
    print("fake agy stderr", file=sys.stderr, flush=True)

    if mode == "hang":
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        log["child_pid"] = child.pid
        save_log()
        time.sleep(60)
        return 0

    if mode == "garbage":
        print('not JSON\n{"event":\n[]\nnull', flush=True)
        emit({"event": "unknown"})

    if mode in ("fail", "quota", "unavailable", "cumulative"):
        error = {
            "fail": "Fake Agy failed",
            "quota": "Quota exceeded. Try again in 30s",
            "unavailable": "Model is currently at capacity",
        }.get(mode)
        usage = {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 0}
        if cumulative := os.environ.get("FAKE_AGY_CUMULATIVE_USAGE"):
            usage.update(json.loads(cumulative))
        emit({
            "event": "result",
            "result": {
                "conversation_id": session,
                "status": "ERROR" if error else "SUCCESS",
                "response": "" if error else prompt[:40],
                "error": error,
                "duration_seconds": 0.1,
                "num_turns": 2 if args.conversation else 1,
                "usage": usage,
            },
        })
        return 1 if error else 0

    if mode == "cache-heavy":
        emit({
            "event": "step_update",
            "step_update": {
                "conversation_id": session,
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "cached ok",
                "usage": {"input_tokens": 50, "cache_read_tokens": 5000, "output_tokens": 10, "thinking_tokens": 5},
            },
        })
        emit({
            "event": "result",
            "result": {
                "conversation_id": session,
                "status": "SUCCESS",
                "response": "cached ok",
                "duration_seconds": 0.2,
                "num_turns": 2 if args.conversation else 1,
                "usage": {"input_tokens": 99999, "cache_read_tokens": 88888, "output_tokens": 999, "thinking_tokens": 500},
            },
        })
        return 0

    emit({"event": "step_update", "step_update": {"conversation_id": session, "step_index": 0, "state": "DONE", "step_type": "user_input"}})
    emit({"event": "step_update", "step_update": {
        "conversation_id": session, "step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "run_command",
        "tool_info": {"name": "run_command", "parameters": {"CommandLine": "echo fake"}, "output": "fake\n"},
        "usage": {"input_tokens": 100, "cache_read_tokens": 40, "output_tokens": 10, "thinking_tokens": 5},
    }})
    emit({"event": "step_update", "step_update": {
        "conversation_id": session, "step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "write_to_file",
        "tool_info": {"name": "write_to_file", "parameters": {"TargetFile": "a.txt"}, "output": "ok"},
        "usage": {"input_tokens": 20, "cache_read_tokens": 10, "output_tokens": 5, "thinking_tokens": 2},
    }})
    emit({"event": "step_update", "step_update": {
        "conversation_id": session, "step_index": 3, "state": "DONE", "step_type": "tool", "tool_name": "replace_file_content",
        "tool_info": {"name": "replace_file_content", "parameters": {"Path": "b.txt"}, "error": {"type": "x", "message": "warn"}},
    }})
    emit({"event": "step_update", "step_update": {
        "conversation_id": session, "step_index": 4, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "Working ",
    }})
    emit({"event": "step_update", "step_update": {
        "conversation_id": session, "step_index": 4, "state": "DONE", "step_type": "agent_response", "text_delta": "on it",
        "usage": {"input_tokens": 30, "cache_read_tokens": 10, "output_tokens": 7, "thinking_tokens": 3},
    }})
    # Emit a deliberately inflated cumulative usage on result when resumed to verify per-step tracking.
    cum_in = 9000 if args.conversation else 150
    cum_cache = 8000 if args.conversation else 60
    cum_out = 900 if args.conversation else 22
    emit({
        "event": "result",
        "result": {
            "conversation_id": session,
            "status": "SUCCESS",
            "response": prompt[:40],
            "duration_seconds": 0.5,
            "num_turns": 2 if args.conversation else 1,
            "usage": {"input_tokens": cum_in, "cache_read_tokens": cum_cache, "output_tokens": cum_out, "thinking_tokens": 10},
        },
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
