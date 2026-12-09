"""Recognize process-name kills in recorded shell commands."""

import re


_OPERATORS = {"|", "||", "&&", "&", ";", "\n", "(", ")", "{", "}"}
_TOKEN = re.compile(r"""&&|\|\||[|&;\n(){}]|"[^"]*"|'[^']*'|[^\s|&;(){}"']+""")
_SHELL_COMMAND_FLAGS = {
    "powershell": {"-command", "-c"},
    "pwsh": {"-command", "-c"},
    "cmd": {"/c", "/k"},
    "bash": {"-c", "-lc"},
    "sh": {"-c", "-lc"},
}


def kill_by_name(command: str) -> bool:
    """Flag common shell forms that select processes by name."""
    args: list[str] = []
    piped_by_name = False
    for token in [*_TOKEN.findall(command), ";"]:
        if token not in _OPERATORS:
            args.append(token)
            continue
        if args:
            program = re.split(r"[/\\]", args[0].strip("'\""))[-1].casefold().removesuffix(".exe")
            switches = [arg.strip("'\"").casefold().split(":", 1)[0] for arg in args[1:]]
            if program in {"pkill", "killall"}:
                return True
            if program == "taskkill" and {"/im", "-im"}.intersection(switches):
                return True
            if program == "stop-process" and (
                {"-name", "-processname"}.intersection(switches)
                or (piped_by_name and "-id" not in switches)
            ):
                return True
            if program == "wmic" and switches[:1] == ["process"]:
                query = " ".join(args[2:])
                if re.search(r"\bname\s*=.*\b(?:delete|call\s+terminate)\s*$", query, re.IGNORECASE):
                    return True
            for index, switch in enumerate(switches, start=1):
                if switch in _SHELL_COMMAND_FLAGS.get(program, ()) and index + 1 < len(args):
                    script = args[index + 1:]
                    if len(script) == 1 and script[0][0] in "'\"":
                        script[0] = script[0][1:-1]
                    if kill_by_name(" ".join(script)):
                        return True
                    break
            if program == "get-process":
                piped_by_name = bool(switches and (
                    not switches[0].startswith("-") or "-name" in switches
                ))
            args.clear()
        if token != "|":
            piped_by_name = False
    return False
