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
    "orch request-approval task T-1 --merge && orch approve T-1",
    "orch request-approval dependencies T-1; python -m orch.cli --config demo.yaml approve T-1",
    "D:\\tools\\orch\\.venv\\Scripts\\orch.exe approve T-1",
    "orch APPROVE T-1",
])
@pytest.mark.parametrize("action", ["approve", "merge", "autopilot accept", "autopilot start", "autopilot resume", "project add", "project new"])
def test_blocked(command: str, action: str) -> None:
    assert hook.PATTERN.search(command.lower().replace("approve", action))


def test_quoted_merge() -> None:
    assert hook.PATTERN.search('"D:/orch tool/orch.exe" --config "a b/config" "merge" T-1')


@pytest.mark.parametrize("command", [
    "uv run orch status T-0001",
    "orch request-approval task T-1 --merge",
    "orch --config demo.yaml request-approval dependencies T-1",
    "orch request-approval setup demo",
    "orch request-approval milestone start M1 demo",
    "orch request-approval milestone resume M1 demo",
    "orch request-approval milestone accept M1 demo",
    "uv run orch review T-1 --pass",
    "uv run pytest -q tests/test_approve.py",
    "git diff src/orch/cli.py | grep approve",
    "rg approve src/orch",
    "uv run orch --config examples/toy/orch.yaml report T-1",
    "cat specs/M3-02-approve.md",
    "git merge orch/T-1",
    "orch status merge",
    "uv run orch --config config.yaml autopilot status demo --json",
    "python -m orch.cli autopilot stop demo",
    "orch _autopilot demo M1",
    "orch autopilot status start",
    "uv run orch --config x autopilot show demo --goal M --json",
])
def test_allowed(command):
    assert not hook.PATTERN.search(command)


@pytest.mark.parametrize("command, blocked", [
    ("orch approve T-1", "approve"), ("orch merge T-1", "merge"), ("orch status", None),
    ('uv run --project x orch --config "a b" autopilot start p --goal M', "autopilot start"),
    ("python -m orch.cli autopilot resume p --goal M", "autopilot resume"),
    ('"D:/orch tool/orch.exe" --config="a b" "autopilot" "ACCEPT" demo --goal M', "autopilot accept"),
    ("python -m orch.cli --config=cfg autopilot show demo --goal M", None),
    ('"D:/orch tool/orch.exe" --config=a "Autopilot"  "START" p', "autopilot start"),
])
def test_packaged_hook_subprocess(command: str, blocked: str | None) -> None:
    import json
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "orch.claude_hook"],
        input=json.dumps({"tool_input": {"command": command}}),
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert result.returncode == (2 if blocked else 0)
    assert ("human-only" in result.stderr) == bool(blocked)
    if blocked:
        assert f"`orch {blocked}` is human-only" in result.stderr
