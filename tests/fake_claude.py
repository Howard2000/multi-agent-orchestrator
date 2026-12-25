"""Offline Claude Code CLI double, also usable through a Windows .cmd wrapper."""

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


PLANNER_SESSION = "fake-planner-session"


def planner_result(mode: str, resume: str | None) -> int:
    if mode == "slow":
        time.sleep(60)
    if diagnostic := os.environ.get("FAKE_CLAUDE_STDERR"):
        print(diagnostic, file=sys.stderr, flush=True)
    if mode == "no-result":
        return 0
    if mode == "nonzero":
        return 19
    if resume is not None:
        assert resume == PLANNER_SESSION, resume
    answer: dict[str, object] = {
        "title": "Drafted task", "tags": ["planner"], "files_hint": ["answer.txt"],
        "acceptance": ["Add a test"], "body": "## Background\nUpdate the answer.",
        "id": "IGNORED", "project": "IGNORED", "base_branch": "ignored",
        "milestone": "ignored", "depends_on": ["IGNORED"],
    }
    if mode in ("review-pass", "review-issues"):
        answer = {"verdict": "pass", "comments": "", "notes": "The change covers the requirement."}
        if mode == "review-issues":
            answer["open_issues"] = [{"for": "T3", "text": " Check parser. "}]
    if mode == "review-limits":
        answer = {"verdict": "pass", "comments": "", "notes": "Handles 429 rate limit and 503 correctly."}
    if mode == "review-changes":
        answer = {"verdict": "changes_requested", "comments": "Handle the edge case.", "notes": ""}
    if mode == "empty-title":
        answer["title"] = ""
    result = json.dumps(answer)
    if mode == "invalid-schema":
        result = '{"title": "missing required fields"}'
    if mode == "invalid" or (mode == "retry" and resume is None):
        result = '{"title": }'
    if mode == "error":
        result = os.environ.get("FAKE_CLAUDE_ERROR", "Fake planner error")
    emit({"type": "result", "subtype": "error_during_execution" if mode == "error" else "success",
          "is_error": mode == "error", "result": result, "session_id": PLANNER_SESSION,
          "total_cost_usd": 0.0123, "usage": {"input_tokens": 101, "cache_read_input_tokens": 11,
                                             "cache_creation_input_tokens": 7, "output_tokens": 13}})
    return 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    if ((required := os.environ.get("FAKE_CLAUDE_REQUIRE_ENV"))
            and os.environ.get(required) != os.environ.get("FAKE_CLAUDE_REQUIRE_VALUE")):
        print(f"required environment variable {required} was not set", file=sys.stderr)
        return 97
    if sys.argv[1:] == ["--version"]:
        print("2.1.0 (Claude Code)\nfake build details")
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument("-p", action="store_true", required=True)
    parser.add_argument("--output-format", choices=["json", "stream-json"], required=True)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--model")
    parser.add_argument("--permission-mode")
    parser.add_argument("--max-turns", type=int)
    parser.add_argument("--allowedTools", nargs="*")
    parser.add_argument("--disallowedTools", nargs="+")
    parser.add_argument("--resume")
    parser.add_argument("--no-session-persistence", action="store_true")
    args = parser.parse_args()
    if args.output_format == "stream-json" and not (args.verbose and args.model and args.permission_mode):
        parser.error("stream-json requires --verbose, --model and --permission-mode")
    prompt = sys.stdin.buffer.read().decode("utf-8")
    log = {"argv": sys.argv[1:], "stdin": prompt, "cwd": str(Path.cwd()), "pid": os.getpid()}

    def save_log() -> None:
        if destination := os.environ.get("FAKE_CLAUDE_LOG"):
            Path(destination).write_text(json.dumps(log, ensure_ascii=False), encoding="utf-8")

    save_log()
    mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
    if args.output_format == "json":
        if destination := os.environ.get("FAKE_CLAUDE_HISTORY"):
            with Path(destination).open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(log, ensure_ascii=False) + "\n")
        print("fake planner stderr", file=sys.stderr, flush=True)
        return planner_result(mode, args.resume)
    if mode in {"review-pass", "review-changes", "review-limits", "error", "nonzero", "no-result"}:
        emit({"type": "system", "subtype": "init", "session_id": PLANNER_SESSION})
        return planner_result(mode, args.resume)
    session = args.resume or str(uuid.uuid4())
    emit({"type": "system", "subtype": "init", "session_id": session})
    print("fake Claude stderr", file=sys.stderr, flush=True)
    if mode == "hang":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        log["child_pid"] = child.pid
        save_log()
        time.sleep(60)
        return 0
    if mode == "garbage":
        print('not JSON\n{"type":\n[]\nnull', flush=True)
        emit({"type": "unknown"})
    emit({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Working on it"},
        {"type": "tool_use", "name": "Bash", "input": {"command": "echo fake"}},
        *[{"type": "tool_use", "name": name, "input": {"file_path": name + ".txt"}}
          for name in ("Edit", "Write", "MultiEdit")],
    ]}})
    emit({"type": "user", "message": {"content": [
        {"type": "tool_result", "is_error": True, "content": "normal tool error"},
    ]}})
    emit({"type": "result", "subtype": "error_during_execution" if mode == "fail" else "success",
          "is_error": mode == "fail", "result": "Fake Claude failed" if mode == "fail" else prompt[:40],
          "session_id": session, "total_cost_usd": 0.0123,
          "usage": {"input_tokens": 101, "cache_read_input_tokens": 11,
                    "cache_creation_input_tokens": 7, "output_tokens": 13}})
    return 1 if mode == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
