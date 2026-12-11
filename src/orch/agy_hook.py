"""Antigravity PreToolUse hook for commands that authorize merges.

`orch approve` (merging a task) and `orch autopilot start|resume` are human-only.
Antigravity user/workspace PreToolUse hooks fail open on non-zero exit codes and treat
`"decision": "allow"` as an auto-approval override, so this hook always exits 0 and emits
`{"decision": "deny", "reason": ...}` when blocking or `{}` when allowing.
"""

import json
import sys

from orch.claude_hook import PATTERN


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


def main() -> int:
    raw = sys.stdin.buffer.read().decode("utf-8-sig", errors="replace")
    try:
        payload = json.loads(raw)
    except ValueError:
        command: object = raw  # fail closed: unparseable input is scanned as a whole
    else:
        if not isinstance(payload, dict):
            command = raw
        else:
            tool_call = payload.get("toolCall")
            args = tool_call.get("args") if isinstance(tool_call, dict) else None
            command = None
            if isinstance(args, dict):
                command = args.get("CommandLine")
                if command is None:
                    command = args.get("command")
            if command is None:
                # Fail closed when hook payload schema is unrecognized or renamed.
                scope = tool_call if isinstance(tool_call, dict) else payload
                command = " ".join(_collect_strings(scope)) + "\n" + raw
    if isinstance(command, list):
        command = " ".join(str(item) for item in command)
    elif not isinstance(command, str):
        command = json.dumps(command)
    if match := PATTERN.search(command):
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
