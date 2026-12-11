"""Antigravity PreToolUse hook for commands that authorize merges.

`orch approve` (merging a task) and `orch autopilot start|resume` are human-only.
Antigravity user/workspace PreToolUse hooks fail open on non-zero exit codes and treat
`"decision": "allow"` as an auto-approval override, so this hook always exits 0 and emits
`{"decision": "deny", "reason": ...}` when blocking or `{}` when allowing.
"""

import json
import sys

from orch.claude_hook import PATTERN
from orch.workers.antigravity import _FILE_CHANGE_TOOLS


def _collect_strings(obj: object) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        result: list[str] = []
        for value in obj.values():
            result.extend(_collect_strings(value))
        return result
    if isinstance(obj, (list, tuple)):
        result = []
        for item in obj:
            result.extend(_collect_strings(item))
        return result
    return []


def _command_texts(payload: object, raw: str) -> list[str]:
    tool_call = payload.get("toolCall") if isinstance(payload, dict) else None
    if isinstance(tool_call, dict):
        name = next(
            (value.casefold() for key in ("name", "toolName", "tool_name")
             if isinstance(value := tool_call.get(key), str)),
            "",
        )
        if any(term in name for term in ("command", "shell", "terminal", "exec", "bash")):
            args = tool_call.get("args")
            if isinstance(args, dict):
                commands = [
                    " ".join(_collect_strings(value))
                    for key in ("CommandLine", "command", "Command", "cmd")
                    if isinstance(value := args.get(key), (str, list))
                ]
                if commands:
                    return commands
            if args is not None:
                return [" ".join(_collect_strings(args))]
        elif name in _FILE_CHANGE_TOOLS or any(
            term in name for term in ("read", "view", "list", "search", "grep", "find")
        ):
            return []

    # Fail closed when the tool or payload schema is unrecognized.
    scope = tool_call if isinstance(tool_call, dict) else payload
    return [" ".join(_collect_strings(scope)), raw]


def main() -> int:
    raw = sys.stdin.buffer.read().decode("utf-8-sig", errors="replace")
    try:
        commands = _command_texts(json.loads(raw), raw)
    except (ValueError, RecursionError):
        commands = [raw]
    for command in commands:
        match = PATTERN.search(command)
        if match is None:
            continue
        action = (match.group("action") or f"autopilot {match.group('autopilot')}").lower()
        print(json.dumps({
            "decision": "deny",
            "reason": f"Blocked: `orch {action}` is human-only. Ask the user to run it themselves.",
        }, ensure_ascii=False))
        return 0
    print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
