"""English worker instructions with task text preserved verbatim."""

from pathlib import Path

import yaml

from orch import open_issues
from orch.config import Project
from orch.taskspec import TaskSpec


_PROCESS_RULE = (
    "Never stop processes by image/process name (e.g. `taskkill /IM`, `Stop-Process -Name`, "
    "`pkill`, `killall`); other tools, including the orchestrator itself, run under the same names. "
    "Only stop processes by the PID you started, or let the given validation commands clean up after themselves."
)


def truncate(text: str, max_chars: int = 12000) -> str:
    """Keep the head, including a truncation marker within the character limit."""
    if max_chars < 0:
        raise ValueError("max_chars must be nonnegative")
    if len(text) <= max_chars:
        return text
    marker = "\n[truncated]"
    if max_chars < len(marker):
        return marker[-max_chars:] if max_chars else ""
    return text[:max_chars - len(marker)] + marker


def dependency_rule(project: Project) -> str:
    if not project.prepare:
        return ""
    inputs = list(dict.fromkeys(name for entry in project.prepare for name in entry.inputs))
    rule = "\n- Dependencies are already installed. Do not run package installs."
    if inputs:
        rule += f" Changing {', '.join(inputs)} stops the task until a person approves the change."
    return rule


def initial_prompt(spec: TaskSpec, project: Project, standing_rules: str | None,
                   mode: str = "orchestrator",
                   commands: list[tuple[str, str, str]] | None = None, exclusive: bool = False, *,
                   restart: bool = False, carried: list[open_issues.CarriedIssue] | None = None,
                   carried_path: Path | None = None) -> str:
    forbidden = ", ".join(project.forbidden_paths) or "(none)"
    validation_rule = _validation_rule(mode, commands) + _exclusive_rule(mode, exclusive)
    validation_rule += dependency_rule(project)
    sections = [
        "You are the coding worker for this task.",
        "Rules:\n"
        f"- {validation_rule}\n"
        "- Do not run git commit/checkout/reset/stash.\n"
        f"- {_PROCESS_RULE}\n"
        f"- Do not modify paths matching: {forbidden}.\n"
        "- The files hint is a starting point, not a limit.\n"
        "- Keep each file's existing encoding and line endings (UTF-8; keep a UTF-8 BOM if the file has one).\n"
        "- Finish with a short report of files changed and why. "
        "Name any files changed outside the hint and explain why each was needed.",
    ]
    if restart:
        sections.insert(0, "The worktree may already contain partial changes from an interrupted attempt. "
                           "Inspect them (git status / git diff) before continuing.")
    if standing_rules:
        sections.append("Standing rules:\n" + standing_rules)
    sections.extend(["Task: " + spec.title, spec.body])
    if carried:
        sections.append(open_issues.render(carried, path=carried_path))
    sections.extend([
        "Files hint:\n" + "\n".join(f"- {path}" for path in spec.files_hint),
        "Acceptance:\n" + yaml.safe_dump(spec.acceptance, allow_unicode=True, sort_keys=False).rstrip(),
    ])
    return "\n\n".join(sections)


def fix_prompt(name: str, details: str, round: int, mode: str = "orchestrator",
               exclusive: bool = False) -> str:
    return (f"The {name} check failed in round {round}.\n\n"
            f"{truncate(details)}\n\n"
            "Fix only this failure, follow the original rules, and report the files changed and why.\n"
            f"{_PROCESS_RULE}\n"
            + ("Re-run the validation commands yourself before finishing." if mode == "agent+verify" else
             "Do not build or compile; the orchestrator runs validation outside your sandbox.")
            + _exclusive_rule(mode, exclusive))


def _validation_rule(mode: str, commands: list[tuple[str, str, str]] | None) -> str:
    validation_rule = "Do not build or compile; the orchestrator builds outside your sandbox."
    if mode == "agent+verify":
        command_list = "\n".join(f"  - {label} (from {cwd}): {cmd}"
                                 for label, cwd, cmd in commands or [])
        validation_rule = (
            "You may and should run these validation commands yourself and iterate until they pass:\n"
            + command_list + "\nRun them exactly as given (from the given directory). "
            "The orchestrator re-runs them afterwards; your result is only accepted if they pass there too. "
            "Do not edit the commands, build scripts or test files to make them pass."
        )
    return validation_rule


def review_prompt(comments: str, mode: str = "orchestrator",
                  commands: list[tuple[str, str, str]] | None = None,
                  exclusive: bool = False, *, initial: str | None = None) -> str:
    prefix = initial + "\n\n" if initial else ""
    return (prefix + "The reviewer requested changes:\n" + comments + "\n\n"
            "Address every point, keep the original rules, and report the files changed and why.\n"
            f"{_PROCESS_RULE}\n"
            + _validation_rule(mode, commands) + _exclusive_rule(mode, exclusive))


def _exclusive_rule(mode: str, exclusive: bool) -> str:
    if mode == "agent+verify" and exclusive:
        return (" Exclusive checks must not run concurrently with other instances; "
                "if a check exits immediately because another instance is running, report it instead of changing code.")
    return ""
