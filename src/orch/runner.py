"""Execute trusted config commands in the orchestrator's process context."""

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path, PureWindowsPath
import re
import shlex
import sys
import threading

from . import proc
from .config import BuildSpec, TestSpec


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


def parse_msbuild(output: str, worktree: Path | None = None) -> list[Issue]:
    issues: list[Issue] = []
    seen: set[tuple] = set()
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
        if worktree is not None:
            try:
                # Windows paths must also parse correctly on non-Windows hosts.
                file = PureWindowsPath(file).relative_to(PureWindowsPath(worktree)).as_posix()
            except ValueError:
                pass
        issue = Issue("warning" if match["severity"] == "warning" else "error",
                      file, line, col, match["code"], _PROJECT.sub("", match["msg"]))
        if issue.key() not in seen:
            seen.add(issue.key())
            issues.append(issue)
    return issues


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
    """Environment additions shared by host and sandbox builds."""
    if build.error_parser == "msbuild":
        return {"VSLANG": "1033", "MSBUILDDISABLENODEREUSE": "1"}
    return {}


def run_build(build: BuildSpec, worktree: Path, log_path: Path, *,
              abort: threading.Event | None = None,
              on_spawn: Callable[[int], None] | None = None) -> BuildResult:
    env = {**os.environ, **build_env(build)}
    result, output = _run(build.cmd, worktree / build.cwd, worktree, log_path,
                          build.timeout_min * 60, abort, env, on_spawn=on_spawn)
    issues = parse_msbuild(output, worktree) if build.error_parser == "msbuild" else []
    errors = [issue for issue in issues if issue.severity == "error"]
    warnings = [issue for issue in issues if issue.severity == "warning"]
    new_warnings = warnings.copy()
    baseline_missing = False
    if build.warning_baseline is not None:
        path = worktree / build.warning_baseline
        try:
            baseline = set(_read(path).splitlines())
        except FileNotFoundError:
            baseline_missing = True
            new_warnings = []
        except OSError as exc:
            raise RunnerError(f"warning_baseline {path}: {exc}") from exc
        else:
            new_warnings = [issue for issue in warnings if issue.baseline_key() not in baseline]
    return BuildResult(result.exit_code == 0 and not result.timed_out and not result.aborted
                       and not errors, result.exit_code, result.timed_out, result.aborted,
                       result.duration_s, errors, warnings, new_warnings, baseline_missing, log_path)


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


def run_test(test: TestSpec, worktree: Path, log_path: Path, *,
             abort: threading.Event | None = None,
             on_spawn: Callable[[int], None] | None = None) -> TestResult:
    result, output = _run(test.cmd, worktree / test.cwd, worktree, log_path,
                          test.timeout_sec, abort, on_spawn=on_spawn)
    return evaluate_test(test, result, output, log_path)


def evaluate_test(test: TestSpec, result: proc.ProcResult, output: str,
                  log_path: Path) -> TestResult:
    """Apply the same pass rules to host and sandbox process results."""
    hits = [text for text in test.pass_if.log_forbid if text in output]
    crashed = (test.pass_if.no_crash and not result.timed_out and not result.aborted
               and result.exit_code is not None and result.exit_code != 0)
    ok = (test.timeout_is_pass if result.timed_out else
          not crashed and (result.exit_code == 0 or not test.pass_if.no_crash))
    return TestResult(test.name, ok and not hits and not result.aborted, result.exit_code,
                      result.timed_out, result.aborted, result.duration_s, crashed, hits, log_path)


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
