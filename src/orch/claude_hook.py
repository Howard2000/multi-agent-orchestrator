"""PreToolUse hook for commands that authorize merges.

`orch approve` (merging a task) is human-only. The deny rules in settings.json match the
literal command text, so variants such as `uv run --project=... orch approve`,
`python -m orch.cli approve` or `orch --config x approve` could slip past them; this hook
matches the subcommand position instead. Exit code 2 blocks the tool call.
"""

import json
import re
import sys

# Match at the subcommand, including after a quoted config path. Never skip
# a whole line just because another command on it is request-approval.
PATTERN = re.compile(
    r"""\borch(?:\.cli|\.exe)?\b["']?(?:\s+--?[\w-]+(?:[= ](?:"[^"]*"|'[^']*'|\S+))?)*"""
    r"""\s+["']?(?:(?P<action>approve|merge|project["']?\s+["']?(?:add|new))\b"""
    r"""|autopilot["']?\s+["']?(?P<autopilot>start|resume|accept)\b)""",
    re.IGNORECASE,
)


def main() -> int:
    raw = sys.stdin.buffer.read().decode("utf-8-sig", errors="replace")
    try:
        command = (json.loads(raw).get("tool_input") or {}).get("command") or ""
    except (ValueError, AttributeError):
        command = raw  # fail closed: unparseable input is scanned as a whole
    if not isinstance(command, str):
        command = json.dumps(command)
    if match := PATTERN.search(command):
        action = (match.group("action") or f"autopilot {match.group('autopilot')}").lower()
        print(f"Blocked: `orch {action}` is human-only. Ask the user to run it themselves.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
