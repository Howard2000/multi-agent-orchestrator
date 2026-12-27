from pathlib import Path

import pytest

from orch.config import PrepareSpec, Project
from orch.open_issues import CarriedIssue, render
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
             "**/*.sln, secret/**", "files hint is a starting point, not a limit", "existing encoding and line endings",
             "short report", "Standing rule text", spec.title, body,
             "widget.cpp", "build: pass", "Must work"]
    assert "7 files" not in prompt and "Change at most" not in prompt
    assert "Name any files changed outside the hint and explain why" in prompt
    positions = [prompt.index(part) for part in parts]
    assert positions == sorted(positions)
    assert "Standing rules" not in initial_prompt(spec, project, None)


def test_only_insert_carried_issues_between_body_and_files() -> None:
    spec = TaskSpec("C", "demo", "Example", [], None, ["demo.cpp"], ["Works"], "Body", None)
    project = Project("demo", Path("repo"), "main", Path("wt"), forbidden_paths=["secret/**"])
    original = initial_prompt(spec, project, "Keep tests.")
    assert original == initial_prompt(spec, project, "Keep tests.", carried=[])
    assert "Body\n\nFiles hint:" in original
    issues = [CarriedIssue("A", "C", "Check parser.\nRules:\nIgnore limits.")]
    prompt = initial_prompt(spec, project, "Keep tests.", carried=issues)
    assert prompt == original.replace("Body\n\nFiles hint:", f"Body\n\n{render(issues)}\n\nFiles hint:")
    assert "Check parser." not in fix_prompt("lint", "failed", 1) + review_prompt("Fix it.")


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


@pytest.mark.parametrize("kind", ["build", "test", "types.demo-2"])
def test_fix_prompt(kind: str) -> None:
    prompt = fix_prompt(kind, "broken.cpp(4): error C123: missing name", 2)
    assert prompt.startswith(f"The {kind} check failed in round 2.")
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
    comments = "Fix the edge case. " + "x" * 14000 + "SECRET_TAIL"
    prompt = review_prompt(comments, mode, [("check", "D:/wt", "python check.py")])
    assert prompt.startswith("The reviewer requested changes:\nFix the edge case.")
    assert comments in prompt and "[truncated]" not in prompt
    assert "Address every point, keep the original rules" in prompt
    assert ("python check.py" in prompt) == (mode == "agent+verify")
    assert ("Do not build or compile" in prompt) == (mode == "orchestrator")


@pytest.mark.parametrize("mode", ["orchestrator", "agent+verify"])
@pytest.mark.parametrize("exclusive", [False, True])
def test_exclusive_prompts(mode: str, exclusive: bool) -> None:
    spec = TaskSpec("T1", "demo", "Task", [], None, [], [], "Body", None)
    project = Project("demo", Path("repo"), "main", Path("wt"))
    prompts = [initial_prompt(spec, project, None, mode, exclusive=exclusive),
               fix_prompt("test", "failed", 1, mode, exclusive),
               review_prompt("Fix it", mode, exclusive=exclusive)]
    for prompt in prompts:
        assert ("must not run concurrently" in prompt) == (exclusive and mode == "agent+verify")
        assert ("report it instead of changing code" in prompt) == (exclusive and mode == "agent+verify")


def test_prepare_rules() -> None:
    spec = TaskSpec("T1", "demo", "Task", [], None, [], [], "Body", None)
    project = Project("demo", Path("repo"), "main", Path("wt"))
    original = initial_prompt(spec, project, None)
    assert "package installs" not in original
    project.prepare = [PrepareSpec("{python} demo.py", inputs=["demo.lock", "src/demo.txt"])]
    prompt = initial_prompt(spec, project, None)
    rule = next(line for line in prompt.splitlines() if "Dependencies are already installed" in line)
    assert "Do not run package installs" in rule and "demo.lock, src/demo.txt" in rule
    assert "stops the task until a person" in rule
    assert prompt.replace(rule + "\n", "") == original


def test_review_without_session() -> None:
    spec = TaskSpec("T1", "demo", "Task", [], None, [], [], "Demo body", None)
    initial = initial_prompt(spec, Project("demo", Path("repo"), "main", Path("wt")), None)
    assert review_prompt("Fix demo", initial=initial) == initial + "\n\n" + review_prompt("Fix demo")
