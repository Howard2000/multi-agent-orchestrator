"""Install the generated Antigravity workflow skill and approval guard into a project."""

from dataclasses import dataclass
from importlib.resources import files
import json
from pathlib import Path
import re
import sys
from typing import Any

from orch.claude_setup import SetupError, orch_command_prefix


HOOK_NAME = "orch-human-only-guard"


@dataclass
class AgySetupResult:
    skill_path: Path
    hooks_path: Path
    hook_added: bool


def render_agy_skill(project: str, orch_cmd: str, tasks_dir: Path) -> str:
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
    text = text.replace("你（Claude）", "你（Antigravity）")
    text = text.replace("用 `run_in_background` 执行 `orch wait <id>`", "以后台异步命令执行 `orch wait <id>`")
    text = text.replace("Claude 可以运行", "Antigravity 可以运行")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return (
        text.rstrip()
        + "\n\nAntigravity never runs `orch approve`, `orch merge`, `orch autopilot start`, "
        "or `orch autopilot resume`. They require a human.\n"
    )


def _section(parent: dict[str, Any], key: str, kind: type,
             path: Path, field: str) -> Any:
    value = parent.setdefault(key, kind())
    if not isinstance(value, kind):
        raise SetupError(f"{path}: {field} must be a {kind.__name__}")
    return value


def setup_agy(target: Path, project: str, config_path: Path, *,
              tasks_dir: Path | None = None, dry_run: bool = False) -> AgySetupResult:
    """Install Antigravity workflow skill and PreToolUse guard for a validated project."""
    target = target.resolve()
    config_path = config_path.resolve()
    if not target.is_dir():
        raise SetupError(f"{target}: target must be an existing directory")
    from orch.config import planning_tasks_dir

    tasks_dir = (tasks_dir or planning_tasks_dir(config_path.parent, project)).resolve()
    prefix = orch_command_prefix(config_path)
    skill = render_agy_skill(project, prefix, tasks_dir)
    skill_path = target / ".agents/skills/orch-workflow/SKILL.md"
    hooks_path = target / ".agents/hooks.json"
    try:
        hooks_config = (json.loads(hooks_path.read_text(encoding="utf-8-sig"))
                        if hooks_path.exists() else {})
    except (OSError, UnicodeError, ValueError) as exc:
        raise SetupError(f"{hooks_path}: {exc}") from exc
    if not isinstance(hooks_config, dict):
        raise SetupError(f"{hooks_path}: hooks.json must be an object")
    guard = _section(hooks_config, HOOK_NAME, dict, hooks_path, HOOK_NAME)
    pre_tool = _section(guard, "PreToolUse", list, hooks_path, f"{HOOK_NAME}.PreToolUse")
    hook_command = f'"{Path(sys.executable).as_posix()}" -m orch.agy_hook'
    hook_added = True
    for entry in pre_tool:
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            continue
        for hook in entry["hooks"]:
            command = hook.get("command") if isinstance(hook, dict) else None
            if isinstance(command, str) and "orch.agy_hook" in command:
                hook["command"] = hook_command
                hook_added = False
    if hook_added:
        pre_tool.append({"matcher": "run_command", "hooks": [{
            "type": "command",
            "command": hook_command,
        }]})
    if not dry_run:
        try:
            skill_path.parent.mkdir(parents=True, exist_ok=True)
            skill_path.write_text(skill, encoding="utf-8", newline="\n")
            hooks_path.parent.mkdir(parents=True, exist_ok=True)
            hooks_path.write_text(json.dumps(hooks_config, ensure_ascii=False, indent=2) + "\n",
                                  encoding="utf-8", newline="\n")
        except OSError as exc:
            raise SetupError(f"{target}/.agents: {exc}") from exc
    return AgySetupResult(skill_path, hooks_path, hook_added)
