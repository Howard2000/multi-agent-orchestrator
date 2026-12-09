import pytest

from orch import claude_hook as hook


@pytest.mark.parametrize("command", [
    "uv run orch approve T-0001",
    "uv run orch approve T-0001 --yes",
    "uv run orch approve T-0001 --mark-merged --yes",
    "uv run --project D:\\tools\\orch orch approve T-1",
    "uv run --project=D:/tools/orch orch approve T-1",
    "uv -q run orch approve T-1",
    "uv run orch --config examples/toy/orch.yaml approve T-1",
    "uv run python -m orch.cli approve T-1",
    "uv run python -m orch.cli --config orch.yaml approve T-1",
    "uv run orch status; uv run orch approve T-1",
    "D:\\tools\\orch\\.venv\\Scripts\\orch.exe approve T-1",
    "orch APPROVE T-1",
])
@pytest.mark.parametrize("action", ["approve", "merge"])
def test_blocked(command: str, action: str) -> None:
    assert hook.PATTERN.search(command.lower().replace("approve", action))


def test_quoted_merge() -> None:
    assert hook.PATTERN.search('"D:/orch tool/orch.exe" --config "a b/config" "merge" T-1')


@pytest.mark.parametrize("command", [
    "uv run orch status T-0001",
    "uv run orch review T-1 --pass",
    "uv run pytest -q tests/test_approve.py",
    "git diff src/orch/cli.py | grep approve",
    "rg approve src/orch",
    "uv run orch --config examples/toy/orch.yaml report T-1",
    "cat specs/M3-02-approve.md",
    "git merge orch/T-1",
    "orch status merge",
])
def test_allowed(command):
    assert not hook.PATTERN.search(command)


@pytest.mark.parametrize("command, expected", [("orch approve T-1", 2), ("orch merge T-1", 2), ("orch status", 0)])
def test_packaged_hook_subprocess(command: str, expected: int) -> None:
    import json
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "orch.claude_hook"],
        input=json.dumps({"tool_input": {"command": command}}),
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert result.returncode == expected
    assert ("human-only" in result.stderr) == (expected == 2)
    if expected == 2:
        assert f"`orch {command.split()[1]}` is human-only" in result.stderr
