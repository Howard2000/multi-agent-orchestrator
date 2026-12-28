"""Probe local worker capabilities in a disposable project checkout."""

from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path, PurePosixPath
import platform
import shutil
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from orch import onboarding, prepare, programs, runner
from orch.config import CheckSpec, CodexConfig, Config, Project, WorkerConfig, resolve_profile
from orch.proc import ProcError, ProcResult
from orch.locks import FileLock, test_lock_path
from orch.workers import Worker, get_worker, merge_env
from orch.worktree import ORCH_TMP, Worktree, WorktreeError, _untracked, create_worktree, git, remove_worktree


_SANDBOX_REPAIR_HINT = (
    "The worker sandbox is not usable for this worker's home directory. If another installation "
    "of the worker re-ran sandbox setup, the shared sandbox accounts' credentials changed: re-run "
    "sandbox setup for this installation from an elevated terminal (or sync its sandbox credentials), "
    "check with `orch doctor <project>`, then `orch reopen <task>`."
)

_SANDBOX_WRITE_REPAIR_HINT = (
    "The worker's sandbox identity lacks write access on these paths. On Windows each Codex home "
    "has its own sandbox capability SIDs; ACEs that Codex adds to the writable root are not "
    "propagated to files that already existed. Make sure the worker runs through the configured "
    "wrapper (one fixed CODEX_HOME). To repair a checkout, re-apply inheritance to its children "
    'as the owning user, e.g. `icacls "<target>\\*" /reset /T /C /Q`, then re-run `orch doctor`.'
)

_SANDBOX_WRITE_PROBE = r'''
import errno
import json
from pathlib import Path
import sys
from uuid import uuid4

print("sandbox write probe started", flush=True)
root = Path.cwd().resolve()


def checkout_path(relative: str) -> Path:
    path = Path(relative)
    if path.anchor or any(part.lower() in {"..", ".git"} for part in path.parts):
        raise OSError(errno.EINVAL, "path is outside the checkout or points to Git metadata")
    candidate = root / path
    # A tracked symlink or an in-place directory junction can point at untracked files.
    try:
        resolved = candidate.resolve(strict=True)
    except RuntimeError as exc:
        raise OSError(errno.ELOOP, "symlink loop") from exc
    if resolved != candidate:
        raise OSError(errno.ELOOP, "path is redirected")
    return candidate


failures: list[dict[str, str]] = []
failed_total = 0


def record(path: str, kind: str, exc: OSError) -> None:
    global failed_total
    failed_total += 1
    if len(failures) < 200:
        code = getattr(exc, "winerror", None) or exc.errno
        failures.append({"path": path, "kind": kind, "error": f"{type(exc).__name__}: {code}"})


with Path(sys.argv[1]).open(encoding="utf-8-sig", newline="\n") as file_list:
    paths = [line.removesuffix("\n") for line in file_list]
paths = [json.loads(path) if path.startswith('"') else path for path in paths]
for path in paths:
    try:
        with checkout_path(path).open("r+b"):
            pass
    except OSError as exc:
        record(path, "file", exc)

parents = {Path("."), *(Path(path).parent for path in paths)}
for parent in sorted(parent.as_posix() for parent in parents):
    try:
        probe = checkout_path(parent) / f".orch-write-probe-{uuid4().hex}"
        with probe.open("xb"):
            pass
        probe.unlink()
    except OSError as exc:
        record(parent, "dir", exc)

result = json.dumps({
    "checked_files": len(paths), "checked_dirs": len(parents),
    "failed_total": failed_total, "failures": failures,
})
try:
    Path(sys.argv[2]).write_text(result, encoding="utf-8")
except OSError:
    # The probe directory may predate the sandbox's inheritable ACE on the checkout root.
    print("sandbox write probe result: " + result, flush=True)
'''


class DoctorError(Exception):
    """A capability report could not be read or written, or cleanup failed."""


@dataclass
class Check:
    name: str
    status: str
    detail: str
    duration_s: float | None = None


@dataclass
class DoctorReport:
    project: str
    host: str
    created: str
    worker: str
    worker_version: str | None
    checks: list[Check]
    capabilities: dict[str, bool | None]
    artifact_suggestions: list[str]
    covered: dict[str, Any] | None = None
    with_build: bool = False
    failed_commands: dict[str, dict[str, str]] = field(default_factory=dict)


def capabilities_path(config: Config, project_name: str) -> Path:
    return config.server.data_dir / "capabilities" / (
        f"{quote(project_name, safe='')}@{quote(platform.node(), safe='')}.json"
    )


def load_capabilities(config: Config, project_name: str) -> dict | None:
    """Return the saved report (including worker identity), or None if absent."""
    path = capabilities_path(config, project_name)
    try:
        report = json.loads(path.read_text(encoding="utf-8-sig"))
        capabilities = report["capabilities"]
        if not isinstance(capabilities, dict):
            raise ValueError("capabilities must be a mapping")
        return report
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DoctorError(f"{path}: {exc}") from exc


def _suggestions(paths: list[str]) -> list[str]:
    counts: Counter[str] = Counter()
    for path in paths:
        for parent in PurePosixPath(path).parents:
            if parent != PurePosixPath("."):
                counts[parent.as_posix()] += 1
    suggestions: set[str] = set()
    for path in paths:
        # Prefer the outermost directory with more than five generated files.
        for parent in reversed(PurePosixPath(path).parents):
            if counts[parent.as_posix()] > 5:
                suggestions.add(parent.as_posix() + "/")
                break
        else:
            suggestions.add(path)
    return sorted(suggestions)[:50]


def _process_detail(result: ProcResult | runner.CheckResult) -> str:
    return (f"exit={result.exit_code}, timed_out={result.timed_out}, "
            f"aborted={result.aborted}")


@dataclass(frozen=True)
class SandboxPreflight:
    ok: bool
    duration_s: float
    aborted: bool
    message: str = ""


def sandbox_repair_hint(config: WorkerConfig | None) -> str:
    if isinstance(config, CodexConfig) and config.sandbox_repair_hint is not None:
        return config.sandbox_repair_hint
    return _SANDBOX_REPAIR_HINT


def _sandbox_args(args: list[str], config: WorkerConfig | None, env: dict[str, str] | None) -> list[str]:
    environment = merge_env(config.env if config else None, env)
    return [programs.require(args[0], environment), *args[1:]]


def run_sandbox_preflight(
    worker: Worker, config: CodexConfig, *, cwd: Path, sandbox: str,
    env: dict[str, str] | None, log_path: Path, abort: threading.Event,
    on_spawn: Callable[[int], None] | None = None,
) -> SandboxPreflight:
    started = time.monotonic()
    message = ""
    try:
        args = _sandbox_args(config.sandbox_preflight_cmd, config, env)
        result = worker.sandbox_exec(args, cwd=cwd, sandbox=sandbox,
                                     env=env, timeout_s=60, log_path=log_path,
                                     abort=abort, on_spawn=on_spawn)
    except FileNotFoundError as exc:
        return SandboxPreflight(False, time.monotonic() - started, False, str(exc))
    except ProcError as exc:
        result = ProcResult(None, False, False, time.monotonic() - started)
        message = str(exc)
    ok = result.exit_code == 0 and not result.timed_out
    if not ok and log_path.is_file():
        message = runner.log_tail(log_path, 20).rstrip("\r\n") or message
    return SandboxPreflight(ok, result.duration_s, result.aborted, message)


@contextmanager
def _sandbox_visible_dir(parent: Path) -> Iterator[Path]:
    """A scratch directory the sandbox identity can read.

    Not tempfile: since Python 3.13, mkdtemp's 0o700 mode becomes an owner-only ACL on
    Windows, so a worker sandbox running as another account cannot open files inside it.
    """
    path = parent / f"run-{uuid4().hex}"
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _probe_sandbox_write(worker: Worker, *, cwd: Path, sandbox: str, env: dict[str, str],
                         abort: threading.Event) -> tuple[str, str]:
    paths = dict.fromkeys(filter(None, git(["ls-files", "-z"], cwd).split("\0")))
    probe_root = cwd / ORCH_TMP / "sandbox-write"
    if probe_root.resolve() != probe_root:
        raise DoctorError(f"{probe_root}: probe directory is redirected")
    probe_root.mkdir(parents=True, exist_ok=True)
    try:
        with _sandbox_visible_dir(probe_root) as probe_dir:
            file_list = probe_dir / "files.txt"
            script = probe_dir / "probe.py"
            output = probe_dir / "result.json"
            log = probe_dir / "probe.log"
            # Quote filenames that would otherwise be ambiguous in a line-based UTF-8 list.
            file_list.write_text("".join(
                (json.dumps(path, ensure_ascii=False) if "\n" in path or path.startswith(('"', "\ufeff"))
                 else path) + "\n" for path in paths
            ), encoding="utf-8", newline="\n")
            script.write_text(_SANDBOX_WRITE_PROBE, encoding="utf-8")

            def failed(detail: str) -> tuple[str, str]:
                tail = runner.log_tail(log, 20).rstrip() if log.is_file() else ""
                if "sandbox write probe started" not in tail:
                    detail += "\nThe Python interpreter could not be started in the sandbox or the probe did not initialize."
                return "fail", "\n".join(filter(None, (detail, tail)))

            try:
                result = worker.sandbox_exec(
                    [sys.executable, "-I", str(script), str(file_list), str(output)],
                    cwd=cwd, sandbox=sandbox, env=env, timeout_s=300, log_path=log, abort=abort,
                )
            except (OSError, ProcError) as exc:
                return failed(str(exc))
            if result.aborted:
                abort.set()
            result_error = f"Sandbox write probe produced no usable result ({_process_detail(result)})"
            if result.timed_out or result.aborted:
                return failed(result_error)
            try:
                data = json.loads(output.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                if result.exit_code != 0 or not log.is_file():
                    return failed(result_error)
                prefix = "sandbox write probe result: "
                lines = log.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                fallback = next((line.removeprefix(prefix) for line in lines if line.startswith(prefix)), None)
                if fallback is None:
                    return failed(result_error)
                data = json.loads(fallback)
            count = data["failed_total"]
            if count:
                denied = "\n".join(failure["path"] for failure in data["failures"][:20])
                return "fail", f"{count} paths failed the write probe\n{denied}\n{_SANDBOX_WRITE_REPAIR_HINT}"
            return "ok", (f"{data['checked_files']} files and {data['checked_dirs']} directories "
                          "writable in the sandbox")
    finally:
        with suppress(OSError):
            probe_root.rmdir()


def probe_prepare_git(project: Project) -> tuple[str, str]:
    try:
        git(["--attr-source=HEAD", "--version"], project.repo)
    except WorktreeError as exc:
        return "fail", (f"{project.name}: prepare requires Git with the global --attr-source option "
                        f"(Git 2.41 or later). Upgrade Git and run orch doctor {project.name} again. {exc}")
    return "ok", "Git supports --attr-source"


def probe_version(worker: Worker) -> tuple[str, str]:
    version = worker.version()
    return ("ok", version) if version is not None else ("fail", f"{worker.name}: version unavailable")


def probe_quota(worker: Worker, abort: threading.Event | None = None) -> tuple[str, str]:
    try:
        quota = worker.remaining_quota(abort=abort)
    except Exception:
        quota = None
    if quota and quota.windows and all(window.used_percent is not None and window.resets_at is not None
                                      for window in quota.windows):
        return "ok", f"{worker.name} remaining quota is readable"
    if worker.type == "codex":
        detail = "unknown" if quota is None else "incomplete" if quota.windows else "unavailable (no windows)"
        return "warn", f"{worker.name} remaining quota is {detail}. Codex credits may be spent."
    return "skip", f"{worker.name} remaining quota is unknown"


def probe_sandbox(worker: Worker, config: CodexConfig, project: Project, data_dir: Path,
                  abort: threading.Event) -> tuple[str, str]:
    data_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=data_dir) as temporary:
        result = run_sandbox_preflight(
            worker, config, cwd=project.repo, sandbox=project.sandbox, env=None,
            log_path=Path(temporary) / "sandbox-preflight.log", abort=abort,
        )
    if result.aborted:
        abort.set()
        return "fail", "aborted"
    if result.ok:
        return "ok", "sandbox preflight passed"
    return "fail", result.message or "sandbox preflight failed"


def run_doctor(config: Config, project_name: str, *, profile: str | None = None,
               build: bool = True, keep_worktree: bool = False,
               abort: threading.Event | None = None) -> DoctorReport:
    project = config.project(project_name)
    if build:
        onboarding.require_approved(config, project)
    selected = resolve_profile(config, [], profile)
    worker = get_worker(config, selected)
    worker_config = config.workers.get(selected.worker)
    abort = abort if abort is not None else threading.Event()
    report = DoctorReport(
        project_name, platform.node(), datetime.now(timezone.utc).isoformat(),
        worker.name, None, [],
        {} if project.checks is not None else {"sandbox_build": None, "sandbox_tests": None}, [],
        covered=onboarding.values(project), with_build=build,
    )
    wt: Worktree | None = None

    def check(name: str, action: Callable[[], tuple[str, str]],
              skip: str | None = None) -> Check:
        entry = Check(name, "skip", "aborted" if abort.is_set() else skip or "")
        report.checks.append(entry)
        if abort.is_set() or skip is not None:
            return entry
        started = time.monotonic()
        try:
            entry.status, entry.detail = action()
        except KeyboardInterrupt:
            abort.set()
            entry.status, entry.detail = "fail", "aborted"
        except Exception as exc:
            entry.status, entry.detail = "fail", str(exc)
        finally:
            entry.duration_s = time.monotonic() - started
        return entry

    def version() -> tuple[str, str]:
        status, detail = probe_version(worker)
        if status == "ok":
            report.worker_version = detail
        if worker_config is not None:
            name = (str(worker_config.wrapper) if isinstance(worker_config, CodexConfig)
                    else worker_config.executable)
            matches = programs.resolve_all(name, merge_env(worker_config.env))
            if not matches:
                return "fail", f"{name} not found on PATH"
            detail += f" ({matches[0]})"
            if len(matches) > 1:
                detail += "\nAlso on PATH: " + ", ".join(map(str, matches[1:]))
        return status, detail

    def sandbox() -> tuple[str, str]:
        assert isinstance(worker_config, CodexConfig)
        return probe_sandbox(worker, worker_config, project, config.server.data_dir, abort)

    def repo() -> tuple[str, str]:
        git(["rev-parse", "--git-dir"], project.repo)
        commit = git(["rev-parse", "--verify", f"{project.base_branch}^{{commit}}"], project.repo)
        if project.prepare:
            status, detail = probe_prepare_git(project)
            if status != "ok":
                return status, detail
        return "ok", f"{project.repo}: {project.base_branch} ({commit.strip()})"

    def worktree() -> tuple[str, str]:
        nonlocal wt
        task_id = "_doctor-" + datetime.now().strftime("%Y%m%d%H%M%S")
        wt = create_worktree(project.repo, project.worktree_root, task_id, project.base_branch)
        (wt.path / ORCH_TMP).mkdir(exist_ok=True)
        return "ok", str(wt.path)

    def prepare_worktree() -> tuple[str, str]:
        assert wt is not None
        log = wt.path / ORCH_TMP / "doctor" / "prepare.log"
        result = prepare.run(project.prepare, wt, log, abort=abort)
        if not result.ok:
            return "fail", f"{result.error}\n{result.tail()}".rstrip()
        return "ok", "Dependencies prepared"

    def sandbox_command(args: list[str], cwd: Path, env: dict[str, str] | None,
                        timeout: float, name: str) -> tuple[ProcResult, str, Path]:
        assert wt is not None
        log = wt.path / ORCH_TMP / "doctor" / f"{name}.log"
        args = _sandbox_args(args, worker_config, env)
        result = worker.sandbox_exec(args, cwd=cwd, sandbox=project.sandbox,
                                     env=env, timeout_s=timeout, log_path=log, abort=abort)
        if result.aborted:
            abort.set()
        return result, log.read_text(encoding="utf-8-sig", errors="replace"), log

    def temp_env(target: Path) -> dict[str, str]:
        return {"TEMP": str(target / ORCH_TMP), "TMP": str(target / ORCH_TMP)}

    def sandbox_write() -> tuple[str, str]:
        if project.isolation == "worktree":
            assert wt is not None
            target = wt.path
        else:
            target = project.repo.resolve()
        return _probe_sandbox_write(worker, cwd=target, sandbox=project.sandbox,
                                    env=temp_env(target), abort=abort)

    def probe_check(spec: CheckSpec, index: int, *, in_sandbox: bool) -> tuple[bool, str]:
        assert wt is not None
        if in_sandbox:
            cwd = wt.path / spec.cwd
            process, output, log = sandbox_command(
                runner.split_command(runner.expand(spec.cmd, wt.path), cwd), cwd,
                {**runner.check_env(spec), **temp_env(wt.path)}, spec.timeout_sec, f"sandbox-check-{index}",
            )
            result = runner.evaluate_check(spec, process, output, wt.path, log)
        else:
            log = wt.path / ORCH_TMP / "doctor" / f"host-check-{index}.log"
            result = runner.run_check(spec, wt.path, log, abort=abort)
            if result.aborted:
                abort.set()
            output = runner.log_tail(log) if not result.ok and not result.errors else ""
        detail = f"{spec.name}: {'ok' if result.ok else 'fail'} ({_process_detail(result)})"
        diagnostic = runner.format_issues(result.errors[:5]) or output[-2000:].strip()
        if diagnostic:
            detail += " " + diagnostic
        return result.ok, detail

    def probe_checks(*, in_sandbox: bool) -> tuple[str, str]:
        details: list[str] = []
        ok = True
        for group in runner.check_groups(always):
            with (FileLock(test_lock_path(config.server.data_dir, project.name), timeout=None, abort=abort)
                  if group[0].exclusive else nullcontext()) as lock:
                if lock is not None and not lock.acquired:
                    return "fail", "\n".join([*details, "aborted"])
                for spec in group:
                    if abort.is_set():
                        return "fail", "\n".join([*details, "aborted"])
                    try:
                        passed, detail = probe_check(spec, len(details), in_sandbox=in_sandbox)
                    except (OSError, ProcError, runner.RunnerError) as exc:
                        passed, detail = False, f"{spec.name}: fail (exit=None) {exc}"
                    details.append(detail)
                    if not passed:
                        ok = False
                        probe = "sandbox_checks" if in_sandbox else "host_checks"
                        report.failed_commands.setdefault(probe, {})[spec.name] = detail
                        if not in_sandbox:
                            return "fail", "\n".join(details)
        return "ok" if ok else "fail", "\n".join(details)

    def sandbox_build() -> tuple[str, str]:
        assert wt is not None and project.build is not None
        spec = project.build
        cwd = wt.path / spec.cwd
        result, output, _ = sandbox_command(
            runner.split_command(runner.expand(spec.cmd, wt.path), cwd), cwd,
            {**runner.build_env(spec), **temp_env(wt.path)}, spec.timeout_min * 60, "sandbox_build",
        )
        issues = runner.parse_msbuild(output, wt.path) if spec.error_parser == "msbuild" else []
        errors = [issue for issue in issues if issue.severity == "error"]
        ok = result.exit_code == 0 and not result.timed_out and not result.aborted and not errors
        detail = _process_detail(result)
        if errors:
            detail += "; " + runner.format_issues(errors[:5])
        elif not ok:
            detail += "; " + output[-2000:].strip()
        return "ok" if ok else "fail", detail

    def host_build() -> tuple[str, str]:
        assert wt is not None and project.build is not None
        result = runner.run_build(project.build, wt.path,
                                  wt.path / ORCH_TMP / "doctor" / "host_build.log", abort=abort)
        if result.aborted:
            abort.set()
        detail = f"exit={result.exit_code}, timed_out={result.timed_out}, aborted={result.aborted}"
        if not result.ok:
            detail += "; " + (runner.format_issues(result.errors[:5]) or runner.log_tail(result.log_path))
        return "ok" if result.ok else "fail", detail

    def sandbox_tests() -> tuple[str, str]:
        if not project.exclusive_tests:
            return run_sandbox_tests()
        with FileLock(test_lock_path(config.server.data_dir, project.name),
                      timeout=None, abort=abort) as lock:
            if not lock.acquired:
                return "fail", "aborted"
            return run_sandbox_tests()

    def run_sandbox_tests() -> tuple[str, str]:
        assert wt is not None
        details: list[str] = []
        ok = True
        for index, test in enumerate(project.tests):
            if abort.is_set():
                return "fail", "; ".join([*details, "aborted"])
            cwd = wt.path / test.cwd
            result, output, log = sandbox_command(
                runner.split_command(runner.expand(test.cmd, wt.path), cwd), cwd,
                temp_env(wt.path), test.timeout_sec, f"test-{index}",
            )
            evaluated = runner.evaluate_test(test, result, output, log)
            ok &= evaluated.ok
            details.append(f"{test.name}: {'ok' if evaluated.ok else 'fail'} "
                           f"({_process_detail(result)}, forbidden_hits={evaluated.forbidden_hits})")
            if not evaluated.ok:
                diagnostic = output[-2000:].strip() or details[-1]
                report.failed_commands.setdefault("sandbox_tests", {})[test.name] = diagnostic
        return "ok" if ok else "fail", "; ".join(details)

    def artifacts() -> tuple[str, str]:
        assert wt is not None
        report.artifact_suggestions = _suggestions(_untracked(wt))
        return ("warn", ", ".join(report.artifact_suggestions)) if report.artifact_suggestions else (
            "ok", "No untracked, non-ignored build artifacts")

    try:
        supported = worker.supports_sandbox_exec()
        unsupported = None if supported else f"{worker.name} does not support sandbox_exec"
        preflight_skip = unsupported
        if preflight_skip is None and project.sandbox == "danger-full-access":
            preflight_skip = "sandbox is disabled by danger-full-access"
        if preflight_skip is None and (not isinstance(worker_config, CodexConfig)
                                       or not worker_config.sandbox_preflight):
            preflight_skip = "sandbox preflight is disabled"
        preflight = check("sandbox", sandbox, preflight_skip)
        sandbox_unavailable = "sandbox unavailable" if preflight.status == "fail" else None
        if sandbox_unavailable and not abort.is_set():
            hint = sandbox_repair_hint(worker_config)
            if hint:
                preflight.detail += "\n" + hint
        check("worker_version", version)
        repository = check("repo", repo)
        checkout = check("worktree", worktree, None if repository.status == "ok" else "repo unavailable")
        unavailable = ("disabled by --no-build" if not build else
                       "worktree unavailable" if checkout.status != "ok" else None)
        prepare_failed = bool(project.prepare) and check("prepare", prepare_worktree, unavailable).status == "fail"
        if prepare_failed:
            unavailable = "prepare failed"
        write_skip = preflight_skip or sandbox_unavailable
        if write_skip is None and project.isolation == "worktree" and checkout.status != "ok":
            write_skip = "worktree unavailable"
        write_check = check("sandbox_write", sandbox_write, write_skip)
        if write_check.status != "skip":
            report.capabilities["sandbox_write"] = write_check.status == "ok"
        if project.checks is not None:
            always = project.checks_for()
            requested = [spec.name for spec in project.checks if spec.run == "requested"]
            checks_skip = unavailable
            if not always and not prepare_failed:
                checks_skip = "no always checks" if requested else "no checks configured"
            sandbox_checks = check("sandbox_checks", lambda: probe_checks(in_sandbox=True),
                                   checks_skip or sandbox_unavailable or unsupported)
            if sandbox_checks.status != "skip" and not abort.is_set():
                report.capabilities["sandbox_checks"] = sandbox_checks.status == "ok"
            host_checks = check("host_checks", lambda: probe_checks(in_sandbox=False), checks_skip or (
                "sandbox checks succeeded" if sandbox_checks.status == "ok" else None))
            if requested:
                note = "\nRequested checks not probed: " + ", ".join(requested)
                sandbox_checks.detail += note
                host_checks.detail += note
        else:
            build_skip = unavailable or ("project.build is not configured" if project.build is None else None)
            sandbox_skip = unavailable if prepare_failed else sandbox_unavailable or build_skip or unsupported
            sandbox_build_check = check("sandbox_build", sandbox_build, sandbox_skip)
            if sandbox_build_check.status != "skip" and not abort.is_set():
                report.capabilities["sandbox_build"] = sandbox_build_check.status == "ok"
            check("host_build", host_build, build_skip or (
                "sandbox build succeeded" if sandbox_build_check.status == "ok" else None))
            # No "does it work with the default TEMP?" probe: writing a file to %TEMP% succeeds
            # in the sandbox while MSBuild's FileTracker still fails there (measured), so a cheap
            # probe gives a misleading answer. Workers always get a worktree-local TEMP instead.
            tests_skip = unavailable if prepare_failed else sandbox_unavailable or unavailable
            tests = check("sandbox_tests", sandbox_tests, tests_skip or (
                "project.tests is not configured" if not project.tests else
                "sandbox build did not succeed" if sandbox_build_check.status != "ok" else None))
            if tests.status != "skip" and not abort.is_set():
                report.capabilities["sandbox_tests"] = tests.status == "ok"
        check("artifacts", artifacts, unavailable)
        check("remaining_quota", lambda: probe_quota(worker, abort))
    finally:
        if wt is not None and not keep_worktree:
            try:
                from orch.cli import _sandbox_delete

                remove_worktree(wt, sandbox_delete=_sandbox_delete(config, project))
                git(["branch", "-D", "--", wt.branch], wt.repo)
            except Exception as exc:
                raise DoctorError(f"{wt.path}: cleanup failed: {exc}") from exc

    path = capabilities_path(config, project_name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(report), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        raise DoctorError(f"{path}: {exc}") from exc
    return report
