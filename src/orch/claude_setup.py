"""Install the generated Claude workflow and approval guard into a project."""

from dataclasses import dataclass
from importlib.resources import files
import json
from pathlib import Path
import re
import sys
from typing import Any

import orch


HUMAN_ONLY_DENY = [
    f"{shell}({prefix}orch {action}{suffix})"
    for action in ("approve", "merge", "autopilot start", "autopilot resume", "autopilot accept")
    for shell in ("Bash", "PowerShell")
    for prefix in ("uv run ", "uv run * ", "")
    for suffix in (" *", "")
]


@dataclass
class SetupResult:
    skill_path: Path
    settings_path: Path
    added_allow: list[str]
    added_deny: list[str]
    hook_added: bool


class SetupError(Exception):
    """The target or its Claude settings could not be prepared."""


def orch_command_prefix(config_path: Path) -> str:
    def quote(path: Path) -> str:
        value = path.resolve().as_posix()
        return f'"{value}"' if " " in value else value

    root = Path(orch.__file__).resolve().parents[2]
    return f"uv run --project {quote(root)} orch --config {quote(config_path)}"


def render_skill(project: str, orch_cmd: str, tasks_dir: Path) -> str:
    template = files("orch") / "assets/skills/orch-workflow/SKILL.md"
    try:
        text = template.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise SetupError(f"{template}: {exc}") from exc
    for key, value in (("PROJECT", project), ("ORCH", orch_cmd),
                       ("TASKS_DIR", tasks_dir.as_posix())):
        text = text.replace("{{" + key + "}}", value)
    remaining = re.search(r"\{\{[^\r\n]*?(?:\}\}|$)", text, re.MULTILINE)
    if remaining:
        raise SetupError(f"{template}: unresolved placeholder {remaining.group()}")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return (text.rstrip() + "\n\nClaude never runs `orch approve` or `orch merge`. "
            "`orch autopilot start`, `orch autopilot resume`, and `orch autopilot accept` also require a human.\n")


def _section(parent: dict[str, Any], key: str, kind: type,
             path: Path, field: str) -> Any:
    value = parent.setdefault(key, kind())
    if not isinstance(value, kind):
        raise SetupError(f"{path}: {field} must be a {kind.__name__}")
    return value


def guard_command(*, project: bool = False) -> str:
    # The global hook runs in arbitrary checkouts. Do not import from the working directory.
    flags = "" if project else " -I"
    return f'"{Path(sys.executable).as_posix()}"{flags} -m orch.claude_hook'


def add_guard(deny: list[str], pre_tool: list[dict[str, Any]], *,
              project: bool = False) -> tuple[list[str], dict[str, Any] | None]:
    """Return only entries we appended. Legacy migration is local to project setup."""
    added = [entry for entry in HUMAN_ONLY_DENY if entry not in deny]
    deny.extend(added)
    command = guard_command(project=project)
    found = False
    for entry in pre_tool:
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            continue
        for hook in entry["hooks"]:
            existing = hook.get("command") if isinstance(hook, dict) else None
            if not isinstance(existing, str):
                continue
            if project and "deny_orch_approve" in existing:
                hook["command"] = command
                found = True
            elif project and "orch.claude_hook" in existing:
                found = True
            elif (entry.get("matcher") == "Bash|PowerShell" and hook.get("type") == "command"
                  and existing == command):
                found = True
    if found:
        return added, None
    guard = {"matcher": "Bash|PowerShell", "hooks": [{"type": "command", "command": command}]}
    pre_tool.append(guard)
    return added, guard


def setup_claude(target: Path, project: str, config_path: Path, *,
                 tasks_dir: Path | None = None, shared: bool = False,
                 dry_run: bool = False) -> SetupResult:
    """Install settings for a project name already validated by the caller."""
    target = target.resolve()
    config_path = config_path.resolve()
    if not target.is_dir():
        raise SetupError(f"{target}: target must be an existing directory")
    from orch.config import planning_tasks_dir

    tasks_dir = (tasks_dir or planning_tasks_dir(config_path.parent, project)).resolve()
    prefix = orch_command_prefix(config_path)
    skill = render_skill(project, prefix, tasks_dir)
    skill_path = target / ".claude/skills/orch-workflow/SKILL.md"
    settings_path = target / ".claude" / ("settings.json" if shared else "settings.local.json")
    try:
        settings = (json.loads(settings_path.read_text(encoding="utf-8-sig"))
                    if settings_path.exists() else {})
    except (OSError, UnicodeError, ValueError) as exc:
        raise SetupError(f"{settings_path}: {exc}") from exc
    if not isinstance(settings, dict):
        raise SetupError(f"{settings_path}: settings must be an object")
    permissions = _section(settings, "permissions", dict, settings_path, "permissions")
    allow = _section(permissions, "allow", list, settings_path, "permissions.allow")
    deny = _section(permissions, "deny", list, settings_path, "permissions.deny")
    hooks = _section(settings, "hooks", dict, settings_path, "hooks")
    pre_tool = _section(hooks, "PreToolUse", list, settings_path, "hooks.PreToolUse")
    added_allow = [entry for entry in (f"Bash({prefix} *)", f"PowerShell({prefix} *)")
                   if entry not in allow]
    allow.extend(added_allow)
    added_deny, guard = add_guard(deny, pre_tool, project=True)
    if not dry_run:
        try:
            skill_path.parent.mkdir(parents=True, exist_ok=True)
            skill_path.write_text(skill, encoding="utf-8", newline="\n")
            settings_path.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n",
                                     encoding="utf-8", newline="\n")
        except OSError as exc:
            raise SetupError(f"{target}/.claude: {exc}") from exc
    return SetupResult(skill_path, settings_path, added_allow, added_deny, guard is not None)
