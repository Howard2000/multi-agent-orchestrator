from pathlib import Path

import pytest

from orch.config import Project
from orch.prompts import fix_prompt, initial_prompt, review_prompt, truncate
from orch.taskspec import TaskSpec


def test_initial_prompt_order_and_verbatim_body() -> None:
    body = "## 修改\n保留  空格 & <内容>\n\n中文要求。"
    spec = TaskSpec("T1", "demo", "Repair widget", [], None, ["widget.cpp"],
                    [{"build": "pass"}, "Must work"], body, None)
    project = Project("demo", Path("repo"), "main", Path("wt"),
                      forbidden_paths=["**/*.sln", "secret/**"], max_changed_files=7)
    prompt = initial_prompt(spec, project, "Standing rule text")
    parts = ["coding worker", "Do not build or compile", "git commit/checkout/reset/stash",
             "**/*.sln, secret/**", "at most 7 files", "existing encoding and line endings",
             "short report", "Standing rule text", spec.title, body,
             "widget.cpp", "build: pass", "Must work"]
    positions = [prompt.index(part) for part in parts]
    assert positions == sorted(positions)
    assert "Standing rules" not in initial_prompt(spec, project, None)


def test_process_cleanup_rule_in_all_prompts() -> None:
    spec = TaskSpec("T1", "demo", "Task", [], None, [], [], "Body", None)
    project = Project("demo", Path("repo"), "main", Path("wt"))
    rule = (
        "Never stop processes by image/process name (e.g. `taskkill /IM`, `Stop-Process -Name`, "
        "`pkill`, `killall`); other tools, including the orchestrator itself, run under the same names. "
        "Only stop processes by the PID you started, or let the given validation commands clean up after themselves."
    )
    assert f"- {rule}" in initial_prompt(spec, project, None).splitlines()
    assert rule in fix_prompt("test", "failed", 1).splitlines()
    assert rule in review_prompt("Fix it").splitlines()


@pytest.mark.parametrize("kind", ["build", "test"])
def test_fix_prompt(kind: str) -> None:
    prompt = fix_prompt(kind, "broken.cpp(4): error C123: missing name", 2)
    assert f"{kind} step failed in round 2" in prompt
    assert "broken.cpp(4): error C123: missing name" in prompt
    assert "Fix only this failure" in prompt and "report" in prompt
    prompt = fix_prompt(kind, "x" * 20000 + "SECRET_TAIL", 1)
    assert "[truncated]" in prompt and "SECRET_TAIL" not in prompt


def test_truncate() -> None:
    assert truncate("abc", 3) == "abc"
    shortened = truncate("head" + "x" * 14000)
    assert shortened.startswith("head") and shortened.endswith("[truncated]")
    assert len(shortened) == 12000
    assert truncate("abc", 0) == ""
    assert len(truncate("abcdef", 3)) <= 3
    with pytest.raises(ValueError, match="max_chars"):
        truncate("abc", -1)
    with pytest.raises(ValueError, match="kind"):
        fix_prompt("unknown", "details", 1)


@pytest.mark.parametrize("mode", ["orchestrator", "agent+verify"])
def test_validation_prompts(mode: str) -> None:
    spec = TaskSpec("T1", "demo", "Task", [], None, [], [], "Body", None)
    project = Project("demo", Path("repo"), "main", Path("wt"))
    command = '"C:/Python/python.exe" "D:/wt/check.py"'
    prompt = initial_prompt(spec, project, None, mode, [("check", "D:/wt", command)])
    fix = fix_prompt("test", "failed", 1, mode)
    if mode == "agent+verify":
        assert command in prompt and "from D:/wt" in prompt
        assert "Run them exactly as given" in prompt
        assert "Do not edit the commands, build scripts or test files" in prompt
        assert "Re-run the validation commands yourself before finishing." in fix
        assert "Do not build or compile" not in prompt + fix
    else:
        assert "Do not build or compile" in prompt and "Do not build or compile" in fix
        assert command not in prompt and "Re-run the validation" not in fix


@pytest.mark.parametrize("mode", ["orchestrator", "agent+verify"])
def test_review_prompt(mode: str) -> None:
    prompt = review_prompt("Fix the edge case. " + "x" * 14000 + "SECRET_TAIL", mode,
                           [("check", "D:/wt", "python check.py")])
    assert prompt.startswith("The reviewer requested changes:\nFix the edge case.")
    assert "[truncated]" in prompt and "SECRET_TAIL" not in prompt
    assert "Address every point, keep the original rules" in prompt
    assert ("python check.py" in prompt) == (mode == "agent+verify")
    assert ("Do not build or compile" in prompt) == (mode == "orchestrator")


@pytest.mark.parametrize("mode", ["orchestrator", "agent+verify"])
@pytest.mark.parametrize("exclusive", [False, True])
def test_exclusive_tests_prompts(mode: str, exclusive: bool) -> None:
    spec = TaskSpec("T1", "demo", "Task", [], None, [], [], "Body", None)
    project = Project("demo", Path("repo"), "main", Path("wt"), exclusive_tests=exclusive)
    prompts = [initial_prompt(spec, project, None, mode),
               fix_prompt("test", "failed", 1, mode, exclusive),
               review_prompt("Fix it", mode, exclusive_tests=exclusive)]
    for prompt in prompts:
        assert ("must not run concurrently" in prompt) == (exclusive and mode == "agent+verify")
        assert ("report it instead of changing code" in prompt) == (exclusive and mode == "agent+verify")
