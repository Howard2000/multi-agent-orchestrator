import json
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from orch import agy_setup, cli
from orch.agy_setup import HOOK_NAME, SetupError, render_agy_skill, setup_agy
from orch.claude_setup import orch_command_prefix


@pytest.mark.parametrize("command,blocked", [
    ("orch approve T-1", "approve"),
    ("orch merge T-1", "merge"),
    ('uv run --project x orch --config "a b" autopilot start p --goal M', "autopilot start"),
    ("python -m orch.cli autopilot resume p --goal M", "autopilot resume"),
    ("orch status", None),
    ("orch review T-1 --pass", None),
    ("orch autopilot status p --json", None),
    ("orch autopilot stop p", None),
    ("git status", None),
])
@pytest.mark.parametrize("arg_key", ["CommandLine", "command"])
def test_agy_hook_subprocess(command: str, blocked: str | None, arg_key: str) -> None:
    payload = {"toolCall": {"id": "toolu_01", "name": "run_command", "args": {arg_key: command}}}
    result = subprocess.run(
        [sys.executable, "-m", "orch.agy_hook"],
        input=json.dumps(payload),
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert result.returncode == 0
    output = json.loads(result.stdout)
    if blocked:
        assert output["decision"] == "deny"
        assert f"`orch {blocked}` is human-only" in output["reason"]
    else:
        assert output == {}
        assert "decision" not in output


@pytest.mark.parametrize("raw_input,should_deny", [
    ('{"toolCall": {"name": "write_to_file", "args": {"CodeContent": "orch approve T-1 --merge"}}}', False),
    ('{"toolCall": {"toolName": "VIEW_FILE", "args": {"command": "orch approve T-1 --merge"}}}', False),
    ('{"toolCall": {"name": "run_command", "args": {"CommandLine": "orch approve T-1 --merge"}}}', True),
    ('{"toolCall": {"name": "do_something", "args": {"x": "orch autopilot start p --goal M"}}}', True),
    ('{"toolCall": {"name": "bash_exec", "args": {"script": "orch approve T-1"}}}', True),
    ('{"toolCall": {"name": 42, "tool_name": "Terminal", "args": {"Command": ["orch", "approve", "T-1"]}}}', True),
    ('{"toolCall": {"name": "shell", "args": {"cmd": "orch approve T-1"}}}', True),
    ('{"toolCall": {"args": {}, "custom": {"nested": ["orch approve T-1"]}}}', True),
    ("not json orch approve T-1", True),
    ("[]", False),
    ('["orch merge T-1"]', True),
    ('{"toolCall": {"args": {"CommandLine": ["orch", "approve", "T-1"]}}}', True),
    ('{"toolCall": {}}', False),
    ('{"toolCall": {"args": {"cmd": "orch approve T-1"}}}', True),
    ('{"command": "orch --config \"a b\" merge T-1"}', True),
    ('{"tool_input": {"command": "orch autopilot start p --goal M"}}', True),
    ('{"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}, "lastUserInput": "never run orch approve T-1"}', False),
])
def test_agy_hook_malformed_and_edge_inputs(raw_input: str, should_deny: bool) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "orch.agy_hook"],
        input=raw_input,
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert result.returncode == 0
    output = json.loads(result.stdout)
    if should_deny:
        assert output["decision"] == "deny"
    else:
        assert output == {}


def test_render_agy_skill(tmp_path: Path) -> None:
    prefix = orch_command_prefix(tmp_path / "orch.yaml")
    text = render_agy_skill("sample-project", prefix, tmp_path / "tasks")
    assert "{{" not in text
    assert yaml.safe_load(text.split("---", 2)[1])["name"] == "orch-workflow"
    assert "sample-project" in text
    assert prefix in text
    assert (tmp_path / "tasks").as_posix() in text
    assert "你（Antigravity）" in text
    assert "以后台异步命令执行 `orch wait <id>`" in text
    assert "Antigravity 可以运行" in text
    assert "Antigravity never runs `orch approve`, `orch merge`, `orch autopilot start`" in text


def test_render_agy_skill_unresolved_placeholder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    template = tmp_path / "assets/skills/orch-workflow/SKILL.md"
    template.parent.mkdir(parents=True)
    template.write_text("\ufeff{{UNKNOWN}}", encoding="utf-8")
    monkeypatch.setattr(agy_setup, "files", lambda package: tmp_path)
    with pytest.raises(SetupError, match="UNKNOWN"):
        render_agy_skill("sample", "orch", tmp_path)


def test_setup_agy_and_rerun(tmp_path: Path) -> None:
    result = setup_agy(tmp_path, "demo", tmp_path / "orch.yaml")
    assert result.skill_path == tmp_path / ".agents/skills/orch-workflow/SKILL.md"
    assert result.hooks_path == tmp_path / ".agents/hooks.json"
    assert result.hook_added is True
    assert result.skill_path.is_file() and result.hooks_path.is_file()
    hooks_data = json.loads(result.hooks_path.read_text(encoding="utf-8"))
    assert hooks_data == {
        HOOK_NAME: {
            "PreToolUse": [{
                "matcher": "run_command",
                "hooks": [{
                    "type": "command",
                    "command": f'"{Path(sys.executable).as_posix()}" -m orch.agy_hook',
                }],
            }]
        }
    }
    before = result.hooks_path.read_bytes(), result.skill_path.read_bytes()
    again = setup_agy(tmp_path, "demo", tmp_path / "orch.yaml")
    assert again.hook_added is False
    assert (again.hooks_path.read_bytes(), again.skill_path.read_bytes()) == before
    assert b"\r\n" not in before[0] + before[1]
    assert not before[1].startswith(b"\xef\xbb\xbf")


def test_setup_agy_preserves_existing_hooks(tmp_path: Path) -> None:
    hooks_path = tmp_path / ".agents/hooks.json"
    hooks_path.parent.mkdir(parents=True)
    other_hook = {"PostToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": "echo ok"}]}]}
    original = {
        "lint-checker": other_hook,
        HOOK_NAME: {
            "Stop": [{"type": "command", "command": "echo stop"}],
            "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": "python -m orch.agy_hook"}]}],
        },
    }
    hooks_path.write_text(json.dumps(original), encoding="utf-8-sig")
    result = setup_agy(tmp_path, "demo", tmp_path / "orch.yaml")
    assert result.hook_added is False
    actual = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert actual["lint-checker"] == other_hook
    assert actual[HOOK_NAME]["Stop"] == original[HOOK_NAME]["Stop"]
    assert actual[HOOK_NAME]["PreToolUse"][0]["hooks"][0]["command"] == (
        f'"{Path(sys.executable).as_posix()}" -m orch.agy_hook'
    )


@pytest.mark.parametrize("content", [
    "{broken",
    "[]",
    json.dumps({HOOK_NAME: []}),
    json.dumps({HOOK_NAME: {"PreToolUse": {}}}),
])
def test_setup_agy_invalid_hooks_untouched(tmp_path: Path, content: str) -> None:
    hooks_path = tmp_path / ".agents/hooks.json"
    hooks_path.parent.mkdir(parents=True)
    hooks_path.write_text(content, encoding="utf-8")
    before = hooks_path.read_bytes()
    with pytest.raises(SetupError, match="hooks.json"):
        setup_agy(tmp_path, "demo", tmp_path / "orch.yaml")
    assert hooks_path.read_bytes() == before
    assert not (tmp_path / ".agents/skills").exists()


def test_setup_agy_dry_run_and_missing_target(tmp_path: Path) -> None:
    result = setup_agy(tmp_path, "demo", tmp_path / "orch.yaml", dry_run=True)
    assert result.hook_added is True
    assert not (tmp_path / ".agents").exists()
    with pytest.raises(SetupError, match="existing directory"):
        setup_agy(tmp_path / "missing", "demo", tmp_path / "orch.yaml")


def test_setup_agy_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                       capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "orch.yaml"
    config.write_text(yaml.safe_dump({
        "version": 1, "server": {"data_dir": str(tmp_path / "data")},
        "codex": {"wrapper": "fake.ps1"},
        "profiles": {"default": {"model": "fake", "effort": "low"}},
        "projects": {"demo": {"repo": ".", "base_branch": "main", "worktree_root": "wt"}},
    }), encoding="utf-8")
    base = ["--config", str(config)]
    assert cli.main(base + ["setup-agy", str(tmp_path), "--project", "unknown"]) == 2
    assert "known projects: demo" in capsys.readouterr().err
    assert cli.main(base + ["setup-agy", str(tmp_path), "--project", "demo", "--dry-run", "--tasks-dir", "custom"]) == 0
    output = capsys.readouterr().out
    assert output.startswith("DRY RUN\n")
    assert str(tmp_path / "custom") in output
    assert not (tmp_path / ".agents").exists()
    assert cli.main(base + ["setup-agy", str(tmp_path), "--project", "demo"]) == 0
    output = capsys.readouterr().out
    assert str(tmp_path / ".agents/skills/orch-workflow/SKILL.md") in output
    assert str(tmp_path / ".agents/hooks.json") in output
    assert orch_command_prefix(config) in output
    assert "Hook added: True" in output
