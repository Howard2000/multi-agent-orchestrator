import json
from pathlib import Path
import sys

import pytest
import yaml

import orch
from orch import claude_setup, cli
from orch.claude_setup import SetupError, orch_command_prefix, render_skill, setup_claude


def test_render_packaged_skill(tmp_path: Path) -> None:
    prefix = orch_command_prefix(tmp_path / "orch.yaml")
    text = render_skill("sample-project", prefix, tmp_path / "tasks")
    assert "{{" not in text
    assert yaml.safe_load(text.split("---", 2)[1])["name"] == "orch-workflow"
    assert "sample-project" in text
    assert prefix in text
    for action in ("start", "resume", "accept", "show", "status", "stop"):
        assert f"`orch autopilot {action}`" in text
    assert "Claude never runs `orch approve` or `orch merge`" in text
    assert (tmp_path / "tasks").as_posix() in text


def test_leftover_placeholder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    template = tmp_path / "assets/skills/orch-workflow/SKILL.md"
    template.parent.mkdir(parents=True)
    template.write_text("\ufeff{{UNKNOWN}}", encoding="utf-8")
    monkeypatch.setattr(claude_setup, "files", lambda package: tmp_path)
    with pytest.raises(SetupError, match="UNKNOWN"):
        render_skill("sample", "orch", tmp_path)


def test_command_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "orch root"
    monkeypatch.setattr(orch, "__file__", str(root / "src/orch/__init__.py"))
    config = tmp_path / "config space/orch.yaml"
    assert orch_command_prefix(config) == (
        f'uv run --project "{root.as_posix()}" orch --config "{config.as_posix()}"'
    )
    monkeypatch.chdir(tmp_path)
    assert orch_command_prefix(Path("orch.yaml")).endswith(
        f"--config {(tmp_path / 'orch.yaml').as_posix()}"
    )
    assert "\\" not in orch_command_prefix(config)


@pytest.mark.parametrize("shared", [False, True])
def test_setup_and_rerun(tmp_path: Path, shared: bool) -> None:
    result = setup_claude(tmp_path, "demo", tmp_path / "orch.yaml", shared=shared)
    assert result.skill_path.is_file()
    assert result.settings_path.name == ("settings.json" if shared else "settings.local.json")
    assert len(result.added_allow) == 2
    assert set(result.added_deny) == {
        f"{shell}({prefix}orch {action}{suffix})"
        for shell in ("Bash", "PowerShell") for prefix in ("uv run ", "uv run * ", "")
        for action in ("approve", "merge", "autopilot start", "autopilot resume", "autopilot accept") for suffix in (" *", "")
    }
    assert result.hook_added
    settings = json.loads(result.settings_path.read_text(encoding="utf-8"))
    assert settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == (
        f'"{Path(sys.executable).as_posix()}" -m orch.claude_hook'
    )
    assert (tmp_path / "tasks/demo").as_posix() in result.skill_path.read_text(encoding="utf-8")
    before = result.settings_path.read_bytes(), result.skill_path.read_bytes()
    again = setup_claude(tmp_path, "demo", tmp_path / "orch.yaml", shared=shared)
    assert again.added_allow == again.added_deny == []
    assert again.hook_added is False
    assert before == (result.settings_path.read_bytes(), result.skill_path.read_bytes())
    assert b"\r\n" not in before[0] + before[1]
    assert not before[1].startswith(b"\xef\xbb\xbf")


@pytest.mark.parametrize("legacy", [False, True])
def test_preserve_settings(tmp_path: Path, legacy: bool) -> None:
    settings_path = tmp_path / ".claude/settings.local.json"
    settings_path.parent.mkdir()
    other_hook = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo ok"}]}
    entries = [other_hook]
    if legacy:
        entries.append({"matcher": "Bash|PowerShell", "hooks": [
            {"type": "command", "command": "python deny_orch_approve.py"}]})
    original = {"extra": "保留", "hooks": {"Stop": [], "PreToolUse": entries},
                "permissions": {"allow": ["Read(*)"], "deny": ["Bash(nope *)"], "ask": []}}
    settings_path.write_text(json.dumps(original), encoding="utf-8-sig")
    result = setup_claude(tmp_path, "demo", tmp_path / "orch.yaml")
    actual = json.loads(settings_path.read_text(encoding="utf-8"))
    assert list(actual) == list(original)
    assert list(actual["hooks"]) == ["Stop", "PreToolUse"]
    assert actual["extra"] == original["extra"]
    assert actual["hooks"]["Stop"] == []
    assert actual["hooks"]["PreToolUse"][0] == other_hook
    if legacy:  # the removed standalone script is migrated to the packaged module in place
        assert len(actual["hooks"]["PreToolUse"]) == 2
        assert actual["hooks"]["PreToolUse"][1]["hooks"][0]["command"] == (
            f'"{Path(sys.executable).as_posix()}" -m orch.claude_hook')
    assert actual["permissions"]["allow"] == ["Read(*)"] + result.added_allow
    assert actual["permissions"]["deny"] == ["Bash(nope *)"] + result.added_deny
    assert list(actual["permissions"]) == ["allow", "deny", "ask"]
    assert result.hook_added is not legacy


@pytest.mark.parametrize("content", ["{broken", "[]", '{"permissions": {"allow": null}}'])
def test_invalid_settings_untouched(tmp_path: Path, content: str) -> None:
    settings = tmp_path / ".claude/settings.local.json"
    settings.parent.mkdir()
    settings.write_text(content, encoding="utf-8")
    before = settings.read_bytes()
    with pytest.raises(SetupError, match="settings.local.json"):
        setup_claude(tmp_path, "demo", tmp_path / "orch.yaml")
    assert settings.read_bytes() == before
    assert not (tmp_path / ".claude/skills").exists()


def test_dry_run_and_missing_target(tmp_path: Path) -> None:
    result = setup_claude(tmp_path, "demo", tmp_path / "orch.yaml", dry_run=True)
    assert result.hook_added and result.added_allow and result.added_deny
    assert not (tmp_path / ".claude").exists()
    with pytest.raises(SetupError, match="existing directory"):
        setup_claude(tmp_path / "missing", "demo", tmp_path / "orch.yaml")


@pytest.mark.parametrize("source", ["argument", "environment", "default"])
def test_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
             capsys: pytest.CaptureFixture[str], source: str) -> None:
    config = tmp_path / "orch.yaml"
    config.write_text(yaml.safe_dump({
        "version": 1, "server": {"data_dir": str(tmp_path / "data")},
        "codex": {"wrapper": "fake.ps1"},
        "profiles": {"default": {"model": "fake", "effort": "low"}},
        "projects": {"demo": {"repo": ".", "base_branch": "main", "worktree_root": "wt"}},
    }), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ORCH_CONFIG", raising=False)
    base = ["--config", str(config)] if source == "argument" else []
    if source == "environment":
        monkeypatch.setenv("ORCH_CONFIG", str(config))
    assert cli.main(base + ["setup-claude", str(tmp_path), "--project", "unknown"]) == 2
    assert "known projects: demo" in capsys.readouterr().err
    args = base + ["setup-claude", str(tmp_path), "--project", "demo"]
    assert cli.main(args + ["--dry-run", "--tasks-dir", "custom"]) == 0
    output = capsys.readouterr().out
    assert output.startswith("DRY RUN\n")
    assert str(tmp_path / "custom") in output
    assert not (tmp_path / ".claude").exists()
    assert cli.main(args) == 0
    output = capsys.readouterr().out
    assert str(tmp_path / ".claude/skills/orch-workflow/SKILL.md") in output
    assert str(tmp_path / ".claude/settings.local.json") in output
    assert orch_command_prefix(config) in output
    assert cli.main(base + ["setup-claude", str(tmp_path / "missing"), "--project", "demo"]) == 2
    assert "existing directory" in capsys.readouterr().err
