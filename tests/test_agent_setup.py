import hashlib
from importlib.resources import files
import json
from pathlib import Path
import sys

import pytest
import yaml

from orch import agent_setup, cli
from orch.claude_setup import HUMAN_ONLY_DENY
from test_home import isolated


SKILL = "skills/orch/SKILL.md"


def test_packaged_skill() -> None:
    text = (files("orch") / "assets" / SKILL).read_text(encoding="utf-8-sig")
    assert len(text) <= 2500
    assert yaml.safe_load(text.split("---", 2)[1])["name"] == "orch"
    assert "mentions" in text and "registered" in text and "Never take over" in text
    assert "Run `orch guide`" in text and "follow" in text
    assert "chat is not an approval" in text and "orch request-approval" in text
    for command in ("approve", "merge", "autopilot start", "autopilot resume", "autopilot accept"):
        assert f"`orch {command}`" in text


def test_missing_agents(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["setup", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "Claude Code not found" in out and "Codex not found" in out
    assert "Antigravity" in out and "not supported" in out
    assert not list(isolated.rglob("*"))


def test_by_program_and_confirmation(isolated: Path, monkeypatch: pytest.MonkeyPatch,
                                     capsys: pytest.CaptureFixture[str]) -> None:
    folder = isolated / "bin"
    folder.mkdir()
    for name in ("codex", "claude"):
        program = folder / (name + (".cmd" if sys.platform == "win32" else ""))
        program.touch(mode=0o755)
    monkeypatch.setenv("ORCH_CONFIG", str(isolated / "missing.yaml"))
    assert cli.main(["setup", "--dry-run"]) == 0
    plan = capsys.readouterr().out
    assert "settings.json" in plan and "PreToolUse" in plan and "Bash(orch approve)" in plan
    assert "setup.json" in plan and plan.count("SKILL.md") == 2
    monkeypatch.setattr("builtins.input", lambda _: "n")
    assert cli.main(["setup"]) == 0
    assert list(isolated.iterdir()) == [folder]
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    assert cli.main(["setup"]) == 0
    settings = isolated / ".claude/settings.json"
    assert settings.is_file()
    record = isolated / "home/setup.json"
    state = json.loads(record.read_bytes())
    for root in (".agents", ".claude"):
        data = (isolated / root / SKILL).read_bytes()
        assert state["skills"][root] == hashlib.sha256(data).hexdigest()
    assert state["deny"] == HUMAN_ONLY_DENY
    assert [state["hook"]] == json.loads(settings.read_bytes())["hooks"]["PreToolUse"]
    assert cli.main(["setup", "--yes", "--remove"]) == 0
    assert not record.exists() and not settings.exists() and not list(isolated.rglob("SKILL.md"))


def test_existing_and_later_changes(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = isolated / ".claude/settings.json"
    path.parent.mkdir()
    other = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo demo"}]}
    original = {"comment": "保留", "hooks": {"Stop": [], "PreToolUse": [other]},
                "permissions": {"allow": [], "deny": [HUMAN_ONLY_DENY[0]]}}
    data = json.dumps(original, ensure_ascii=False).encode("utf-8-sig")
    path.write_bytes(data)
    agent_setup.setup(yes=True)
    first = json.loads(path.read_bytes())
    assert list(first) == list(original)
    assert first["hooks"]["PreToolUse"][0] == other
    assert first["permissions"]["deny"] == HUMAN_ONLY_DENY
    assert next(path.parent.glob("settings.json*.bak")).read_bytes() == data
    record = isolated / "home/setup.json"
    assert HUMAN_ONLY_DENY[0] not in json.loads(record.read_bytes())["deny"]
    before = {p: p.stat().st_mtime_ns for p in isolated.rglob("*") if p.is_file()}
    agent_setup.setup(yes=True)
    assert before == {p: p.stat().st_mtime_ns for p in isolated.rglob("*") if p.is_file()}
    assert "No changes" in capsys.readouterr().out
    first["permissions"]["deny"].append("Bash(demo)")
    first["comment"] = "changed"
    path.write_text(json.dumps(first), encoding="utf-8")
    agent_setup.setup(remove=True, dry_run=True)
    assert record.exists() and json.loads(path.read_bytes()) == first
    agent_setup.setup(remove=True, yes=True)
    original["permissions"]["deny"].append("Bash(demo)")
    original["comment"] = "changed"
    assert json.loads(path.read_bytes()) == original


def test_remove_rule_from_older_version(isolated: Path) -> None:
    path = isolated / ".claude/settings.json"
    path.parent.mkdir()
    agent_setup.setup(yes=True)
    record = isolated / "home/setup.json"
    old_rule = "Bash(orch demo *)"
    assert old_rule not in HUMAN_ONLY_DENY
    state = json.loads(record.read_bytes())
    state["deny"].append(old_rule)
    record.write_text(json.dumps(state), encoding="utf-8")
    settings = json.loads(path.read_bytes())
    settings["permissions"]["deny"].extend([old_rule, "Bash(demo)"])
    path.write_text(json.dumps(settings), encoding="utf-8")
    agent_setup.setup(yes=True)
    agent_setup.setup(remove=True, yes=True)
    assert json.loads(path.read_bytes()) == {"permissions": {"deny": ["Bash(demo)"]}}


@pytest.mark.parametrize("append", [False, True])
def test_moved_interpreter(isolated: Path, monkeypatch: pytest.MonkeyPatch,
                           capsys: pytest.CaptureFixture[str], append: bool) -> None:
    path = isolated / ".claude/settings.json"
    path.parent.mkdir()
    other = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo demo"}]}
    original = {"hooks": {"PreToolUse": [other]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    first = isolated / "clone/python.exe"
    second = isolated / "tools/orch/python.exe"
    monkeypatch.setattr(sys, "executable", str(first))
    agent_setup.setup(yes=True)
    settings = json.loads(path.read_bytes())
    later = {"type": "command", "command": "echo later"}
    if append:
        settings["hooks"]["PreToolUse"][1]["hooks"].append(later)
        path.write_text(json.dumps(settings), encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(second))
    agent_setup.setup(dry_run=True)
    assert "update PreToolUse" in capsys.readouterr().out
    assert json.loads(path.read_bytes()) == settings
    agent_setup.setup(yes=True)
    expected = {"type": "command", "command": f'"{second.as_posix()}" -I -m orch.claude_hook'}
    guard = {"matcher": "Bash|PowerShell", "hooks": [expected]}
    assert json.loads((isolated / "home/setup.json").read_bytes())["hook"] == guard
    if append:
        guard["hooks"].append(later)
        original["hooks"]["PreToolUse"].append({"matcher": "Bash|PowerShell", "hooks": [later]})
    assert json.loads(path.read_bytes())["hooks"]["PreToolUse"] == [other, guard]
    agent_setup.setup(remove=True, yes=True)
    assert json.loads(path.read_bytes()) == original


def test_edited_hook_and_existing_skill(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skill = isolated / ".claude" / SKILL
    skill.parent.mkdir(parents=True)
    skill.write_text("demo", encoding="utf-8")
    settings = isolated / ".claude/settings.json"
    settings.write_text('{"permissions":{"deny":[]},"hooks":{}}', encoding="utf-8")
    agent_setup.setup(yes=True)
    installed = json.loads(settings.read_bytes())
    hook = installed["hooks"]["PreToolUse"][0]
    hook["hooks"][0]["timeout"] = 10
    settings.write_text(json.dumps(installed), encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(isolated / "tools/orch/python.exe"))
    agent_setup.setup(yes=True)
    agent_setup.setup(remove=True, yes=True)
    assert skill.read_bytes() == b"demo"
    assert json.loads(settings.read_bytes()) == {"permissions": {"deny": []}, "hooks": {"PreToolUse": [hook]}}


def test_existing_hook_is_not_owned(isolated: Path) -> None:
    path = isolated / ".claude/settings.json"
    path.parent.mkdir()
    hook = {"matcher": "Bash|PowerShell", "hooks": [
        {"type": "command", "command": f'"{Path(sys.executable).as_posix()}" -I -m orch.claude_hook'}]}
    original = {"hooks": {"PreToolUse": [hook]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    agent_setup.setup(yes=True)
    assert "hook" not in json.loads((isolated / "home/setup.json").read_bytes())
    agent_setup.setup(remove=True, yes=True)
    assert json.loads(path.read_bytes()) == original


def test_moved_interpreter_already_has_user_hook(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = isolated / ".claude/settings.json"
    path.parent.mkdir()
    agent_setup.setup(yes=True)
    monkeypatch.setattr(sys, "executable", str(isolated / "tools/orch/python.exe"))
    user_hook = {"matcher": "Bash|PowerShell", "hooks": [
        {"type": "command", "command": agent_setup.guard_command(), "timeout": 10}]}
    settings = json.loads(path.read_bytes())
    settings["hooks"]["PreToolUse"].append(user_hook)
    path.write_text(json.dumps(settings), encoding="utf-8")
    agent_setup.setup(yes=True)
    assert json.loads(path.read_bytes())["hooks"]["PreToolUse"] == [user_hook]
    assert "hook" not in json.loads((isolated / "home/setup.json").read_bytes())
    agent_setup.setup(remove=True, yes=True)
    assert json.loads(path.read_bytes()) == {"hooks": {"PreToolUse": [user_hook]}}


def test_later_hook_in_same_matcher(isolated: Path) -> None:
    path = isolated / ".claude/settings.json"
    path.parent.mkdir()
    agent_setup.setup(yes=True)
    settings = json.loads(path.read_bytes())
    later = {"type": "command", "command": "echo demo"}
    settings["hooks"]["PreToolUse"][0]["hooks"].append(later)
    path.write_text(json.dumps(settings), encoding="utf-8")
    agent_setup.setup(remove=True, yes=True)
    assert json.loads(path.read_bytes()) == {"hooks": {"PreToolUse": [
        {"matcher": "Bash|PowerShell", "hooks": [later]}]}}


def test_settings_changed_during_prompt(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = isolated / ".claude/settings.json"
    path.parent.mkdir()
    path.write_bytes(b"{}")

    def edit(prompt: str) -> str:
        path.write_bytes(b'{"comment":"demo"}')
        return "y"

    monkeypatch.setattr("builtins.input", edit)
    assert cli.main(["setup"]) == 2
    assert path.read_bytes() == b'{"comment":"demo"}'
    assert [p for p in isolated.rglob("*") if p.is_file()] == [path]


@pytest.mark.parametrize("automatic", [False, True])
def test_skill_update_and_edits(isolated: Path, monkeypatch: pytest.MonkeyPatch,
                                capsys: pytest.CaptureFixture[str], automatic: bool) -> None:
    (isolated / ".claude").mkdir()
    (isolated / ".codex").mkdir()
    agent_setup.setup(yes=True)
    edited = isolated / ".agents" / SKILL
    edited.write_bytes(b"edited")
    new = isolated / "assets" / SKILL
    new.parent.mkdir(parents=True)
    new.write_bytes(b"demo")
    monkeypatch.setattr(agent_setup, "files", lambda package: isolated)
    monkeypatch.setattr(agent_setup, "__version__", "1.0")
    if automatic:
        assert cli.main([]) == 0
    else:
        agent_setup.setup(yes=True)
    assert (isolated / ".claude" / SKILL).read_bytes() == b"demo"
    assert edited.read_bytes() == b"edited"
    agent_setup.setup(remove=True, yes=True)
    assert edited.read_bytes() == b"edited"
    assert "Keeping edited" in capsys.readouterr().out
    assert not (isolated / ".claude" / SKILL).exists()


@pytest.mark.parametrize("data", [b"{", b"\xff", b"[]", b'{"permissions":{"deny":{}}}',
                                   b'{"hooks":{"PreToolUse":[null]}}', b'{"hooks":{},"hooks":{}}'])
def test_invalid_settings_no_writes(isolated: Path, data: bytes, capsys: pytest.CaptureFixture[str]) -> None:
    path = isolated / ".claude/settings.json"
    path.parent.mkdir()
    path.write_bytes(data)
    (isolated / ".agents").mkdir()
    assert cli.main(["setup", "--yes"]) == 2
    assert str(path) in capsys.readouterr().err
    assert path.read_bytes() == data
    assert [p for p in isolated.rglob("*") if p.is_file()] == [path]
