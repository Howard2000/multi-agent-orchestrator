"""Read-only next steps for the current Git checkout."""

from dataclasses import asdict
import json
from pathlib import Path
import re
from string import Template
from typing import Any

from orch import doctor, home, onboarding, project_setup
from orch.config import Config, ConfigError, Project
from orch.worktree import git


_ASSETS = Path(__file__).parent / "assets" / "guide"
_LIMIT = 6000
_DIAGNOSTIC_LIMIT = 2600
_MAX_FAILURES = 20


def _sections() -> dict[str, str]:
    source = (_ASSETS / "onboarding.md").read_text(encoding="utf-8-sig")
    sections = {}
    for section in source.removeprefix("## ").split("\n## "):
        name, _, body = section.partition("\n")
        sections[name] = body.strip()
    return sections


def _diagnostics(failures: dict[str, str], *, limit: int = _DIAGNOSTIC_LIMIT, count: int = _MAX_FAILURES) -> str:
    # Keep the command name and the tail of each failure even for very long logs.
    lines = []
    budget = limit // min(len(failures), count)
    for name, detail in failures.items():
        label = json.dumps(name, ensure_ascii=False)[1:-1][:80]
        output = json.dumps(detail, ensure_ascii=False)[1:-1]
        available = budget - len(label) - 3
        lines.append(f"{label}: {output[-available:]}")
        if len(lines) == count:
            break
    return "\n".join(lines)


def _render(state: str, **fields: Any) -> dict[str, Any]:
    sections = _sections()
    if state == "ready":
        template = (_ASSETS / "workflow.md").read_text(encoding="utf-8-sig")
    else:
        template = sections[state]
    # Quote names and paths as data. Only interpolate simple project names into commands.
    display = {key: json.dumps(value, ensure_ascii=False)[:400] for key, value in fields.items()
               if isinstance(value, str)}
    if state == "needs_approval":
        name = fields["project"]
        display["argument"] = " " + name if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name) else ""
        display["reason"] = sections["pending" if fields["pending"] else "changed"]
    if state == "ready":
        test_note = sections["untried"] if fields["tests_not_tried"] else ""
        if failures := fields["sandbox_test_failures"]:
            excerpt = _diagnostics(failures, limit=150, count=1)
            test_note = Template(sections["sandbox_tests_failed"]).substitute(diagnostics=excerpt)
        fields["test_note"] = display["test_note"] = test_note
    if state == "needs_proposal":
        display["detected"] = "\n".join(json.dumps(guess, ensure_ascii=False) for guess in fields["guesses"])[:2000]
    if "failures" in fields:
        display["diagnostics"] = _diagnostics(fields["failures"])
        if len(fields["failures"]) > _MAX_FAILURES:
            display["diagnostics"] += "\n" + sections["more_failures"]
    display["proposal"] = sections["proposal"]
    if state == "verification_failed":
        display["proposal"] = (sections["correction"] + "\n" + sections["proposal"]
                               if fields["home_config"] else sections["external_config"])
    text = Template(template).substitute(display).strip()
    return {"state": state, **fields, "text": text[:_LIMIT]}


def current(config: Config | None) -> dict[str, Any]:
    matches = home.matching_projects(config) if config else []
    if config is None or not matches:
        if not git(["rev-parse", "--show-toplevel"], Path.cwd(), check=False).strip():
            return _render("no_git")
        return _render("not_registered")
    if len(matches) > 1:
        return _render("ambiguous", projects=matches)
    return for_project(config, config.project(matches[0]))


def for_project(config: Config, project: Project) -> dict[str, Any]:
    """Also used after init and propose, where the checkout is already identified."""
    name = project.name
    if home.is_home_config(config.path):
        directory = onboarding.setup_directory(config, project)
        if (directory / "proposal.yaml").is_file():
            return _render("needs_approval", project=name, pending=True)
        if not (directory / "approved.json").is_file():
            try:
                guesses = project_setup.detect_build(project.repo)
            except OSError as exc:
                raise ConfigError(f"{project.repo}: {exc}") from exc
            return _render("needs_proposal", project=name, base_branch=project.base_branch,
                           guesses=[asdict(guess) for guess in guesses])
        try:
            onboarding.require_approved(config, project)
        except onboarding.CommandsNotApproved as exc:
            if exc.stale_config:
                return _render("stale_config", project=name)
            return _render("needs_approval", project=name, pending=False)
    return _verification(config, project)


def _verification(config: Config, project: Project) -> dict[str, Any]:
    name = project.name
    try:
        report = doctor.load_capabilities(config, name)
    except doctor.DoctorError:
        report = None
    if (not report or report.get("with_build") is not True or report.get("project") != name
            or report.get("covered") != onboarding.values(project) or not isinstance(report.get("checks"), list)):
        return _render("needs_doctor", project=name)
    checks = {item["name"]: item for item in report["checks"]
              if isinstance(item, dict) and isinstance(item.get("name"), str)}
    commands = report.get("failed_commands", {})

    def status(key: str) -> str | None:
        return checks.get(key, {}).get("status")

    def failed(keys: list[str]) -> dict[str, str]:
        failures = {}
        for key in keys:
            if status(key) != "fail":
                continue
            details = commands.get(key) if isinstance(commands, dict) else None
            if isinstance(details, dict) and details:
                for command, detail in details.items():
                    failures[f"{key} / {command}"] = str(detail)[-_DIAGNOSTIC_LIMIT:]
            else:
                failures[key] = str(checks[key].get("detail", ""))[-_DIAGNOSTIC_LIMIT:]
        return failures

    environment = failed(["worker_version", "sandbox", "sandbox_write"])
    if environment:
        return _render("environment_failed", project=name, failures=environment)

    required = ["repo", "worktree"]
    if project.prepare:
        required.append("prepare")
    if project.checks is not None:
        alternatives = ["host_checks", "sandbox_checks"] if project.checks_for() else []
    else:
        alternatives = ["sandbox_build", "host_build"] if project.build else []

    # A host success compensates for a sandbox command failure, but never for
    # a broken sandbox. Doctor never probes legacy tests on the host, so
    # sandbox test failures are advisory once the build is verified.
    failures = failed(required)
    passed = not alternatives or any(status(key) == "ok" for key in alternatives)
    if not passed:
        failures.update(failed(alternatives))
    if failures:
        return _render("verification_failed", project=name, failures=failures,
                       home_config=home.is_home_config(config.path))
    if not passed or any(status(key) != "ok" for key in required):
        return _render("needs_doctor", project=name)
    return _render("ready", project=name, base_branch=project.base_branch, tasks_dir=str(project.tasks_dir),
                   plan_path=str(project.plan_path),
                   tests_not_tried=bool(project.tests) and status("sandbox_tests") in (None, "skip"),
                   sandbox_test_failures=failed(["sandbox_tests"]) if project.tests else {})
