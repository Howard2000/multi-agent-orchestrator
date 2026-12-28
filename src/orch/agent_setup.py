"""Plan per-user agent integration, recording only the additions we own."""

from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
from importlib.resources import files
import json
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
import time
from typing import Any

from orch import __version__, home, programs
from orch.claude_setup import SetupError, add_guard, guard_command


def _read(path: Path) -> bytes | None:
    if path.is_symlink():
        raise SetupError(f"{path}: refusing to replace a symbolic link")
    try:
        data = path.read_bytes()
        data.decode("utf-8-sig")
        return data
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        raise SetupError(f"{path}: {exc}") from exc


def _object(path: Path, data: bytes) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate key {key!r}")
            result[key] = value
        return result

    try:
        obj = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique)
        if not isinstance(obj, dict):
            raise ValueError("expected a JSON object")
        return obj
    except (ValueError, RecursionError) as exc:
        raise SetupError(f"{path}: {exc}") from exc


def _json(value: dict[str, Any], previous: bytes | None) -> bytes:
    text = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    if previous and b"\r\n" in previous:
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8-sig" if previous and previous.startswith(b"\xef\xbb\xbf") else "utf-8")


@dataclass
class Change:
    path: Path
    before: bytes | None
    after: bytes | None
    description: str


def _apply(changes: list[Change]) -> None:
    # Stage even the backup and ownership record before replacing the first file.
    with ExitStack() as cleanup:
        staged: dict[Path, Path] = {}
        for change in changes:
            if _read(change.path) != change.before:
                raise SetupError(f"{change.path}: changed during setup, please retry")
            if change.after is not None:
                change.path.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=change.path.parent, delete=False) as stream:
                    temp = Path(stream.name)
                    cleanup.callback(temp.unlink, missing_ok=True)
                    stream.write(change.after)
                    staged[change.path] = temp
        for change in changes:
            if change.after is None:
                change.path.unlink()
            else:
                staged[change.path].replace(change.path)


def _check_state(path: Path, state: dict[str, Any]) -> None:
    skills = state.get("skills")
    deny = state.get("deny", [])
    hook = state.get("hook")
    created = state.get("created", [])
    if not (state.keys() <= {"version", "skills", "deny", "hook", "created"}
            and isinstance(state.get("version"), str)
            and isinstance(skills, dict) and skills.keys() <= {".claude", ".agents"}
            and all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in skills.values())
            and isinstance(deny, list) and all(isinstance(item, str) for item in deny)
            and ("hook" not in state or _valid_guard(hook))
            and isinstance(created, list) and all(k in ("file", "permissions", "deny", "hooks", "PreToolUse")
                                                  for k in created)):
        raise SetupError(f"{path}: unexpected setup record")


def _valid_guard(entry: Any) -> bool:
    if not isinstance(entry, dict) or entry.get("matcher") != "Bash|PowerShell":
        return False
    hooks = entry.get("hooks")
    return (isinstance(hooks, list) and len(hooks) == 1 and isinstance(hooks[0], dict)
            and hooks[0].get("type") == "command" and isinstance(hooks[0].get("command"), str)
            and hooks[0]["command"].endswith(" -m orch.claude_hook"))


def _sync_owned_hook(pre_tool: list[dict[str, Any]], state: dict[str, Any], remove: bool) -> str | None:
    guard = state.get("hook")
    if not guard:
        return None
    saved = guard["hooks"][0]
    current = guard_command()
    if not remove and saved["command"] == current:
        return None
    # Prefer the exact entry. A person may also have appended commands to its matcher.
    entry = next((item for item in pre_tool if item == guard), None)
    if entry is None:
        entry = next((item for item in pre_tool if item.get("matcher") == guard["matcher"]
                      and len(item["hooks"]) > 1 and saved in item["hooks"]), None)
        if entry is None:
            return None
    hooks = entry["hooks"]
    # If someone already installed the new command, retire ours without claiming theirs.
    if remove or any(item.get("matcher") == guard["matcher"] and hook.get("type") == "command"
                     and hook.get("command") == current for item in pre_tool for hook in item["hooks"]):
        if len(hooks) == 1:
            pre_tool.remove(entry)
        else:
            hooks.remove(saved)
        del state["hook"]
        return f"remove PreToolUse {saved['command']}"
    previous = saved["command"]
    hooks[hooks.index(saved)]["command"] = current
    saved["command"] = current
    return f"update PreToolUse {previous} to {current}"


def _guard(path: Path, state: dict[str, Any], remove: bool) -> list[Change]:
    before = _read(path)
    if before is None and remove:
        return []
    settings = _object(path, before) if before is not None else {}
    created = state.setdefault("created", [])
    if before is None and "file" not in created:
        created.append("file")
    # Remember empty containers too. Only prune ones we created, and only when empty.
    for section, key in (("permissions", "deny"), ("hooks", "PreToolUse")):
        if section not in settings and not remove:
            settings[section] = {}
            if section not in created:
                created.append(section)
        parent = settings.get(section, {})
        if not isinstance(parent, dict) or not isinstance(parent.get(key, []), list):
            raise SetupError(f"{path}: expected {section}.{key} to be a list")
        if key not in parent and not remove:
            parent[key] = []
            if key not in created:
                created.append(key)
    permissions = settings.get("permissions", {})
    deny = permissions.get("deny", [])
    pre_tool = settings.get("hooks", {}).get("PreToolUse", [])
    for key in ("allow", "deny", "ask"):
        rules = permissions.get(key, [])
        if not isinstance(rules, list) or not all(isinstance(rule, str) for rule in rules):
            raise SetupError(f"{path}: invalid permissions.{key}")
    for entry in pre_tool:
        if (not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list)
                or not all(isinstance(hook, dict) for hook in entry["hooks"])):
            raise SetupError(f"{path}: invalid hooks.PreToolUse entry")

    details = []
    if change := _sync_owned_hook(pre_tool, state, remove):
        details.append(change)
    if remove:
        for rule in state.get("deny", []):
            if rule in deny:
                deny.remove(rule)
                details.append(f"remove {rule}")
        for section, key in (("permissions", "deny"), ("hooks", "PreToolUse")):
            parent = settings.get(section, {})
            if key in created and parent.get(key) == []:
                del parent[key]
                details.append(f"remove empty {section}.{key}")
            if section in created and settings.get(section) == {}:
                del settings[section]
                details.append(f"remove empty {section}")
    else:
        added, guard = add_guard(deny, pre_tool)
        owned = state.setdefault("deny", [])
        owned.extend(rule for rule in added if rule not in owned)
        details.extend(f"add {rule}" for rule in added)
        if guard:
            state["hook"] = guard
            details.append(f"add PreToolUse {guard['hooks'][0]['command']}")
    delete = remove and not settings and "file" in created
    if not details and not delete:
        return []
    changes = []
    if before is not None:
        backup = path.with_name(f"{path.name}.{time.time_ns()}.bak")
        changes.append(Change(backup, None, before, "Back up settings"))
    changes.append(Change(path, before, None if delete else _json(settings, before),
                          ("Remove" if delete else "Edit") + "\n  " + "\n  ".join(details)))
    return changes


def _skills(roots: list[str], state: dict[str, Any], remove: bool, refresh: bool) -> list[Change]:
    owned = state["skills"]
    changes = []
    if not remove and roots:
        asset = files("orch") / "assets/skills/orch/SKILL.md"
        skill = asset.read_text(encoding="utf-8-sig").encode("utf-8")
    for root in roots:
        path = Path.home() / root / "skills/orch/SKILL.md"
        before = _read(path)
        if before is not None and hashlib.sha256(before).hexdigest() != owned.get(root):
            print(f"Keeping edited or pre-existing skill {path}", file=sys.stderr if refresh else sys.stdout)
            continue
        if remove:
            if before is not None:
                changes.append(Change(path, before, None, "Remove skill"))
        elif before != skill and (before is not None or not refresh):
            changes.append(Change(path, before, skill, "Update skill" if before is not None else "Install skill"))
            owned[root] = hashlib.sha256(skill).hexdigest()
    return changes


def setup(*, remove: bool = False, dry_run: bool = False, yes: bool = False, refresh: bool = False) -> None:
    """Validate all inputs before prompting or creating any file."""
    record = home.home_dir() / "setup.json"
    raw = _read(record)
    if refresh and raw is None:
        return
    state = _object(record, raw) if raw is not None else {"skills": {}, "version": __version__}
    _check_state(record, state)
    if refresh and state.get("version") == __version__:
        return
    changes: list[Change] = []
    roots = list(state["skills"])
    try:
        if not remove and not refresh:
            roots = []
            for name, program, root in (("Claude Code", "claude", ".claude"), ("Codex", "codex", ".agents")):
                present = (programs.resolve(program) or (Path.home() / root).is_dir()
                           or (program == "codex" and (Path.home() / ".codex").is_dir()))
                print(f"{name} {'found' if present else 'not found'}")
                if present:
                    roots.append(root)
            print("Antigravity user setup is not supported yet.")
        guard_needed = any(k in state for k in ("created", "hook", "deny")) if remove else ".claude" in roots
        if not refresh and guard_needed:
            changes.extend(_guard(Path.home() / ".claude/settings.json", state, remove))
        changes.extend(_skills(roots, state, remove, refresh))
        state["version"] = __version__
        if remove and raw is not None:
            changes.append(Change(record, raw, None, "Remove setup record"))
        elif not remove and (changes or raw is not None and state != _object(record, raw)):
            changes.append(Change(record, raw, _json(state, raw), "Record setup"))
        if not refresh:
            if not changes:
                print("No changes needed.")
                return
            for change in changes:
                print(f"{change.path}  {change.description}")
            if dry_run:
                return
            if not yes:
                try:
                    answer = input("Apply these changes? [y/N] ")
                except EOFError:
                    answer = ""
                if answer.strip().lower() not in {"y", "yes"}:
                    print("Cancelled.")
                    return
        _apply(changes)
    except (OSError, UnicodeError) as exc:
        raise SetupError(f"Agent setup failed: {exc}") from exc


def refresh_skills() -> None:
    """A stale or unreadable setup record must not prevent ordinary CLI use."""
    try:
        setup(refresh=True)
    except SetupError as exc:
        print(f"Could not refresh orch skills: {exc}", file=sys.stderr)
