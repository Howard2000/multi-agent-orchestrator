"""Execute trusted config commands in the orchestrator's process context."""

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, replace
from itertools import groupby
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import shlex
import sys
import threading

from . import proc
from .config import PARSERS as PARSERS, BuildSpec, CheckSpec, TestSpec


class RunnerError(Exception):
    """A runner command or log could not be handled."""


def expand(cmd: str, worktree: Path) -> str:
    """Expand config placeholders; paths with spaces must be quoted in config."""
    def quoted(value: str) -> str:
        return f'"{value}"' if " " in value else value

    return cmd.replace("{python}", quoted(sys.executable)).replace("{worktree}", quoted(str(worktree)))


def split_command(cmd: str, cwd: Path) -> list[str]:
    """Split without a shell; standalone calls use cwd as the worktree."""
    try:
        args = shlex.split(expand(cmd, cwd), posix=False)
    except ValueError as exc:
        raise RunnerError(f"cmd (cwd={cwd}): {exc}") from exc
    args = [arg[1:-1] if arg.startswith('"') and arg.endswith('"') else arg
            for arg in args]
    if not args or not args[0]:
        raise RunnerError(f"cmd (cwd={cwd}): empty executable")
    if ("/" in args[0] or "\\" in args[0]) and not Path(args[0]).is_absolute():
        args[0] = str((cwd / args[0]).resolve())
    return args


@dataclass(frozen=True)
class Issue:
    severity: str
    file: str
    line: int | None
    col: int | None
    code: str
    msg: str

    def key(self) -> tuple[str, str, int | None, str, str]:
        return self.severity, self.file.lower(), self.line, self.code, self.msg

    def baseline_key(self) -> str:
        return f"{self.file.lower()}|{self.code}|{self.msg}"


_DIAGNOSTIC = re.compile(
    r"^\s*(?:\d+>)?(?P<file>.+?)\s*:\s*"
    r"(?P<severity>fatal error|error|warning)\s+(?P<code>\w+)\s*:\s*(?P<msg>.*)$"
)
_LOCATION = re.compile(r"^(.*)\((\d+)(?:,(\d+))?\)$")
_PROJECT = re.compile(r"\s+\[[^\[\]]+\.(?:vcxproj|csproj|vbproj|fsproj|proj)\]\s*$", re.I)


def _issue_path(file: str, worktree: Path | None, cwd: str | None) -> str:
    if worktree is None:
        return file
    # Windows diagnostics must also parse correctly on non-Windows hosts.
    root = PureWindowsPath(str(worktree))
    path = PureWindowsPath(file)
    if not path.anchor:
        if cwd is None:
            return file
        # Only cwd-relative diagnostics need lexical resolution. Keep MSBuild
        # paths in the same form as existing warning baselines.
        path = PureWindowsPath(ntpath.normpath(root / cwd / path))
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return file


def _collect_issues(parsed: Iterable[Issue], worktree: Path | None, cwd: str | None = None) -> list[Issue]:
    issues: list[Issue] = []
    seen: set[tuple] = set()
    for issue in parsed:
        file = _issue_path(issue.file, worktree, cwd)
        if file != issue.file:
            issue = replace(issue, file=file)
        key = issue.key()
        if key not in seen:
            seen.add(key)
            issues.append(issue)
    return issues


def _diagnostics(output: str) -> Iterator[Issue]:
    for text in output.lstrip("\ufeff").splitlines():
        match = _DIAGNOSTIC.match(text)
        if match is None:
            continue
        file = match["file"].strip()
        line = col = None
        location = _LOCATION.match(file)
        if location:
            file = location[1]
            line = int(location[2])
            col = int(location[3]) if location[3] else None
        yield Issue("warning" if match["severity"] == "warning" else "error",
                    file, line, col, match["code"], _PROJECT.sub("", match["msg"]))


def parse_msbuild(output: str, worktree: Path | None = None) -> list[Issue]:
    return _collect_issues(_diagnostics(output), worktree)


def _number(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _regex_issues(spec: CheckSpec, output: str) -> Iterator[Issue]:
    try:
        pattern = re.compile(spec.pattern or "")
    except (re.error, OverflowError, RecursionError) as exc:
        raise RunnerError(f"{spec.name}.pattern: {exc}") from exc
    if not {"file", "msg"}.issubset(pattern.groupindex):
        raise RunnerError(f"{spec.name}.pattern requires named groups 'file' and 'msg'")
    for text in output.lstrip("\ufeff").splitlines():
        match = pattern.search(text)
        if match is None:
            continue
        groups = match.groupdict()
        if groups["file"] is None or groups["msg"] is None:
            continue
        warning = (groups.get("severity") or "").lower().startswith("warn")
        yield Issue("warning" if warning else "error", groups["file"],
                    _number(groups.get("line")), _number(groups.get("col")),
                    groups.get("code") or "", groups["msg"])


def _eslint_entries(output: str) -> list[object]:
    decoder = json.JSONDecoder()
    output = output.lstrip("\ufeff")
    for match in re.finditer(r"^\[", output, re.MULTILINE):
        try:
            entries, _ = decoder.raw_decode(output, match.start())
        except (ValueError, RecursionError):
            continue
        if isinstance(entries, list):
            return entries
    return []


def _eslint_issues(output: str) -> Iterator[Issue]:
    for entry in _eslint_entries(output):
        if not isinstance(entry, dict):
            continue
        file, messages = entry.get("filePath"), entry.get("messages")
        if not isinstance(file, str) or not file or not isinstance(messages, list):
            continue
        for item in messages:
            if not isinstance(item, dict):
                continue
            severity, msg, code = item.get("severity"), item.get("message"), item.get("ruleId")
            line, col = item.get("line"), item.get("column")
            if type(severity) is not int or severity not in (1, 2) or not isinstance(msg, str):
                continue
            if code is not None and not isinstance(code, str):
                continue
            if (line is not None and type(line) is not int) or (col is not None and type(col) is not int):
                continue
            yield Issue("error" if severity == 2 else "warning", file, line, col, code or "", msg)


def parse_issues(spec: CheckSpec, output: str, worktree: Path | None) -> list[Issue]:
    if spec.parser == "none":
        return []
    if spec.parser == "msbuild":
        return parse_msbuild(output, worktree)
    if spec.parser == "tsc":
        return _collect_issues(_diagnostics(output), worktree, spec.cwd)
    if spec.parser == "regex":
        return _collect_issues(_regex_issues(spec, output), worktree, spec.cwd)
    if spec.parser == "eslint-json":
        return _collect_issues(_eslint_issues(output), worktree)
    raise RunnerError(f"{spec.name}.parser: unknown parser {spec.parser!r}")


def format_issues(issues: list[Issue]) -> str:
    rendered: list[str] = []
    for issue in issues:
        location = issue.file
        if issue.line is not None:
            location += f"({issue.line}" + (f",{issue.col}" if issue.col is not None else "") + ")"
        rendered.append(f"{location}: {issue.severity} {issue.code}: {issue.msg}")
    return "\n".join(rendered)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")


def _run(cmd: str, cwd: Path, worktree: Path, log_path: Path, timeout: float,
         abort: threading.Event | None, env: dict[str, str] | None = None,
         on_spawn: Callable[[int], None] | None = None,
         ) -> tuple[proc.ProcResult, str]:
    stderr_path = log_path.with_name(log_path.name + ".stderr")
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("w", encoding="utf-8") as log:
            result = proc.run_streaming(
                split_command(expand(cmd, worktree), cwd), cwd=cwd, stdin_text=None,
                encoding="utf-8", timeout_s=timeout, on_stdout_line=log.write,
                stderr_path=stderr_path, abort=abort, env=env, on_spawn=on_spawn,
            )
        return result, _read(log_path) + "\n" + _read(stderr_path)
    except (OSError, proc.ProcError) as exc:
        raise RunnerError(f"cmd (cwd={cwd}, log_path={log_path}): {exc}") from exc


@dataclass
class CheckResult:
    name: str
    ok: bool
    exit_code: int | None
    timed_out: bool
    aborted: bool
    duration_s: float
    crashed: bool
    forbidden_hits: list[str]
    errors: list[Issue]
    warnings: list[Issue]
    new_warnings: list[Issue]
    baseline_missing: bool
    log_path: Path
    first_failure: "CheckResult | None" = None

    @property
    def flaky(self) -> bool:
        return self.ok and self.first_failure is not None

    def event_fields(self) -> dict[str, object]:
        fields: dict[str, object] = dict(
            name=self.name, ok=self.ok, exit=self.exit_code, timed_out=self.timed_out,
            aborted=self.aborted, duration_s=self.duration_s, crashed=self.crashed,
            forbidden_hits=self.forbidden_hits, issues=[asdict(issue) for issue in self.errors[:20]],
            error_count=len(self.errors), warning_count=len(self.warnings),
            new_warnings=[asdict(issue) for issue in self.new_warnings[:20]], log_path=str(self.log_path),
        )
        if first := self.first_failure:
            fields["attempts"] = 2
            fields["first_failure"] = dict(exit=first.exit_code, log_path=str(first.log_path),
                                           issues=[asdict(issue) for issue in first.errors[:5]])
            if self.ok:
                fields["flaky"] = True
        return fields


def run_with_retry(spec: CheckSpec, log: Path, attempt: Callable[[Path], CheckResult], *,
                   stopped: Callable[[], bool] | None = None) -> CheckResult:
    first = attempt(log)
    if (spec.retry != 1 or first.ok or first.aborted or first.timed_out
            or (stopped is not None and stopped())):
        return first
    final = attempt(log.with_suffix(".retry.log"))
    return replace(final, first_failure=first, duration_s=first.duration_s + final.duration_s)


def check_passed(event: dict) -> bool:
    if "ok" in event:
        return bool(event["ok"])
    return event.get("exit") in (None, 0) and not event.get("timed_out") and not event.get("aborted")


def check_status(event: dict) -> str:
    if not check_passed(event):
        return "failed"
    return "passed (flaky)" if event.get("flaky") else "passed"


def check_groups(checks: list[CheckSpec]) -> Iterator[list[CheckSpec]]:
    """Group adjacent checks that share a lock requirement, preserving order."""
    for _, group in groupby(checks, key=lambda check: check.exclusive):
        yield list(group)


def check_env(spec: CheckSpec) -> dict[str, str]:
    """Environment additions shared by host and sandbox checks."""
    if spec.parser == "msbuild":
        return {"VSLANG": "1033", "MSBUILDDISABLENODEREUSE": "1"}
    return {}


def run_check(spec: CheckSpec, worktree: Path, log_path: Path, *,
              abort: threading.Event | None = None,
              on_spawn: Callable[[int], None] | None = None) -> CheckResult:
    additions = check_env(spec)
    env = {**os.environ, **additions} if additions else None
    result, output = _run(spec.cmd, worktree / spec.cwd, worktree, log_path,
                          spec.timeout_sec, abort, env, on_spawn=on_spawn)
    return evaluate_check(spec, result, output, worktree, log_path)


def evaluate_check(spec: CheckSpec, result: proc.ProcResult, output: str,
                   worktree: Path | None, log_path: Path) -> CheckResult:
    """Apply the same pass rules to host and sandbox process results."""
    hits = [text for text in spec.pass_if.log_forbid if text in output]
    crashed = (spec.pass_if.no_crash and not result.timed_out and not result.aborted
               and result.exit_code is not None and result.exit_code != 0)
    exit_ok = (spec.timeout_is_pass if result.timed_out else
               result.exit_code == 0 or not spec.pass_if.no_crash)
    issues = parse_issues(spec, output, worktree)
    errors = [issue for issue in issues if issue.severity == "error"]
    warnings = [issue for issue in issues if issue.severity == "warning"]
    new_warnings = warnings.copy()
    baseline_missing = False
    if spec.warning_baseline is not None:
        if worktree is None:
            raise RunnerError(f"{spec.name}.warning_baseline requires a worktree")
        path = worktree / spec.warning_baseline
        try:
            baseline = set(_read(path).splitlines())
        except FileNotFoundError:
            baseline_missing = True
            new_warnings = []
        except OSError as exc:
            raise RunnerError(f"warning_baseline {path}: {exc}") from exc
        else:
            new_warnings = [issue for issue in warnings if issue.baseline_key() not in baseline]
    ok = exit_ok and not result.aborted and not hits and not errors
    return CheckResult(spec.name, ok, result.exit_code, result.timed_out, result.aborted,
                       result.duration_s, crashed, hits, errors, warnings, new_warnings,
                       baseline_missing, log_path)


@dataclass
class BuildResult:
    ok: bool
    exit_code: int | None
    timed_out: bool
    aborted: bool
    duration_s: float
    errors: list[Issue]
    warnings: list[Issue]
    new_warnings: list[Issue]
    baseline_missing: bool
    log_path: Path


def build_env(build: BuildSpec) -> dict[str, str]:
    return check_env(CheckSpec.from_build(build))


def run_build(build: BuildSpec, worktree: Path, log_path: Path, *,
              abort: threading.Event | None = None,
              on_spawn: Callable[[int], None] | None = None) -> BuildResult:
    result = run_check(CheckSpec.from_build(build), worktree, log_path, abort=abort, on_spawn=on_spawn)
    return BuildResult(result.ok, result.exit_code, result.timed_out, result.aborted,
                       result.duration_s, result.errors, result.warnings, result.new_warnings,
                       result.baseline_missing, result.log_path)


def write_warning_baseline(warnings: list[Issue], path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        keys = sorted({issue.baseline_key() for issue in warnings})
        path.write_text("".join(key + "\n" for key in keys), encoding="utf-8")
    except OSError as exc:
        raise RunnerError(f"warning_baseline {path}: {exc}") from exc


def log_tail(path: Path, lines: int = 40) -> str:
    if lines <= 0:
        return ""
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            return "".join(deque(stream, maxlen=lines)).lstrip("\ufeff")
    except OSError as exc:
        raise RunnerError(f"log_path {path}: {exc}") from exc


@dataclass
class TestResult:
    name: str
    ok: bool
    exit_code: int | None
    timed_out: bool
    aborted: bool
    duration_s: float
    crashed: bool
    forbidden_hits: list[str]
    log_path: Path


def _test_result(result: CheckResult) -> TestResult:
    return TestResult(result.name, result.ok, result.exit_code, result.timed_out, result.aborted,
                      result.duration_s, result.crashed, result.forbidden_hits, result.log_path)


def run_test(test: TestSpec, worktree: Path, log_path: Path, *,
             abort: threading.Event | None = None,
             on_spawn: Callable[[int], None] | None = None) -> TestResult:
    result = run_check(CheckSpec.from_test(test), worktree, log_path, abort=abort, on_spawn=on_spawn)
    return _test_result(result)


def evaluate_test(test: TestSpec, result: proc.ProcResult, output: str,
                  log_path: Path) -> TestResult:
    return _test_result(evaluate_check(CheckSpec.from_test(test), result, output, None, log_path))


def run_tests(tests: list[TestSpec], worktree: Path, out_dir: Path, round: int, *,
              abort: threading.Event | None = None, stop_on_fail: bool = True,
              on_spawn: Callable[[int], None] | None = None) -> list[TestResult]:
    results: list[TestResult] = []
    for test in tests:
        if abort is not None and abort.is_set():
            break
        result = run_test(test, worktree, out_dir / f"r{round}.test.{test.name}.log",
                          abort=abort, on_spawn=on_spawn)
        results.append(result)
        if result.aborted or (stop_on_fail and not result.ok):
            break
    return results
