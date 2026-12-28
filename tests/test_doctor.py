from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import threading
from typing import Any
from unittest.mock import Mock

import pytest
import yaml

from orch import doctor, onboarding
from orch.cli import main
from orch.config import BuildSpec, CheckSpec, PassIf, PrepareSpec, TestSpec as CommandTest
from orch.doctor import DoctorError, DoctorReport, capabilities_path, load_capabilities, run_doctor
from orch.pipeline import resolve_validation_mode
from orch.proc import ProcResult
from orch.workers.codex import CodexWorker
from orch.worktree import ORCH_TMP, WorktreeError, git, open_worktree, remove_worktree
from test_pipeline import PipelineEnv, configure_install, pipeline_env


NAMES = ["sandbox", "worker_version", "repo", "worktree", "sandbox_write", "sandbox_build", "host_build",
         "sandbox_tests", "artifacts", "remaining_quota"]


@pytest.fixture
def env(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> PipelineEnv:
    env = pipeline_env
    for key in ("FAKE_CODEX_DENY_TEMP", "FAKE_CODEX_SANDBOX_FAIL", "FAKE_CODEX_PREFLIGHT_FAIL"):
        monkeypatch.delenv(key, raising=False)
    temporary = env.root / "default-temp"
    temporary.mkdir()
    monkeypatch.setenv("TEMP", str(temporary))
    monkeypatch.setenv("TMP", str(temporary))
    env.config.project("demo").build = BuildSpec('{python} -c "print(123)"', error_parser="none")
    return env


def statuses(report: DoctorReport) -> dict[str, str]:
    assert [check.name for check in report.checks] == NAMES
    return {check.name: check.status for check in report.checks}


def assert_removed(env: PipelineEnv) -> None:
    project = env.config.project("demo")
    assert not list(project.worktree_root.glob("_doctor-*"))
    assert not git(["branch", "--list", "orch/_doctor-*"], project.repo).strip()


def test_worker_installations(env: PipelineEnv) -> None:
    config = env.config.codex
    first = env.root / ("codex.cmd" if os.name == "nt" else "codex")
    first.write_bytes(config.wrapper.read_bytes())
    first.chmod(0o755)
    second = env.root / "other" / first.name
    second.parent.mkdir()
    second.touch(mode=0o755)
    config.wrapper = Path("codex")
    config.env.update(PATH=os.pathsep.join([str(first.parent), str(second.parent)]), PATHEXT=".CMD")
    config.sandbox_preflight = False
    report = run_doctor(env.config, "demo", build=False)
    version = report.checks[NAMES.index("worker_version")]
    assert version.status == "ok" and report.worker_version == "codex-cli 0.167.0"
    assert version.detail.index(str(first)) < version.detail.index(str(second))
    assert config.wrapper == Path("codex")
    assert_removed(env)


def test_resolved_sandbox_commands(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    config = env.config.codex
    program = env.root / ("demo.cmd" if os.name == "nt" else "demo")
    program.touch(mode=0o755)
    config.env.update(PATH=str(env.root), PATHEXT=".CMD")
    config.sandbox_preflight_cmd = ["demo", "probe"]
    project = env.config.project("demo")
    project.build = None
    project.checks = [CheckSpec("unit", "demo test")]
    calls: list[list[str]] = []

    def sandbox_exec(self: CodexWorker, args: list[str], **kwargs: Any) -> ProcResult:
        if args[1:2] == ["-I"]:
            return run_write_probe(args, **kwargs)
        calls.append(args)
        log = kwargs["log_path"]
        log.parent.mkdir(parents=True, exist_ok=True)
        log.touch()
        return ProcResult(0, False, False, 0)

    monkeypatch.setattr(CodexWorker, "sandbox_exec", sandbox_exec)
    report = run_doctor(env.config, "demo")
    assert report.capabilities["sandbox_checks"] is True
    assert calls == [[str(program), "probe"], [str(program), "test"]]
    assert config.sandbox_preflight_cmd == ["demo", "probe"]
    assert project.checks[0].cmd == "demo test"
    assert_removed(env)


def test_missing_sandbox_program(env: PipelineEnv) -> None:
    config = env.config.codex
    config.env["PATH"] = str(env.root)
    config.sandbox_preflight_cmd = ["missing-demo"]
    result = doctor.run_sandbox_preflight(
        CodexWorker(config), config, cwd=env.config.project("demo").repo, sandbox="workspace-write",
        env=None, log_path=env.root / "demo.log", abort=threading.Event(),
    )
    assert not result.ok and "missing-demo not found on PATH" in result.message


@pytest.mark.parametrize("isolation,use_log", [("worktree", False), ("in-place", False), ("worktree", True)])
def test_sandbox_write_probe(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                             isolation: str, use_log: bool) -> None:
    project = env.config.project("demo")
    project.isolation = isolation
    nested = project.repo / "nested"
    nested.mkdir()
    tracked_file = nested / "tracked file.txt"
    tracked_file.write_bytes(b"tracked contents")
    (project.repo / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    git(["add", ".gitignore", "nested"], project.repo)
    git(["commit", "-m", "Add write probe fixture"], project.repo)
    paths = git(["ls-files", "-z"], project.repo).rstrip("\0").split("\0")
    original = CodexWorker.sandbox_exec
    targets: list[Path] = []

    def sandbox_exec(self: CodexWorker, args: list[str], **kwargs: Any) -> ProcResult:
        if args[1:2] != ["-I"]:
            return original(self, args, **kwargs)
        cwd: Path = kwargs["cwd"]
        targets.append(cwd)
        assert kwargs["env"] == {key: str(cwd / ORCH_TMP) for key in ("TEMP", "TMP")}
        assert kwargs["timeout_s"] == 300
        assert kwargs["sandbox"] == project.sandbox
        assert Path(args[2]).is_relative_to(cwd / ORCH_TMP / "sandbox-write")

        extra = cwd / "extra"
        extra.mkdir()
        untracked = extra / "untracked.txt"
        untracked.write_bytes(b"untracked")
        ignored = extra / "file.ignored"
        ignored.write_bytes(b"ignored")
        metadata = cwd / ".git"
        if metadata.is_dir():
            metadata = metadata / "probe-test"
            metadata.write_bytes(b"metadata")
        untouched = [untracked, ignored, metadata]
        watched = [*(cwd / path for path in paths), *untouched]
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in watched}
        output = Path(args[-1])
        try:
            for path in untouched:
                path.chmod(stat.S_IREAD)
            if use_log:
                output.mkdir()
            execution = run_write_probe(args, **kwargs)
        finally:
            for path in untouched:
                path.chmod(stat.S_IREAD | stat.S_IWRITE)
        assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in watched} == before
        if use_log:
            assert "sandbox write probe result: " in kwargs["log_path"].read_text(encoding="utf-8")
        else:
            data = json.loads(output.read_text(encoding="utf-8"))
            assert data == {"checked_files": len(paths), "checked_dirs": 2,
                            "failed_total": 0, "failures": []}
        assert not list(cwd.rglob(".orch-write-probe-*"))
        return execution

    monkeypatch.setattr(CodexWorker, "sandbox_exec", sandbox_exec)
    report = run_doctor(env.config, "demo", build=False)
    checkout = Path(report.checks[NAMES.index("worktree")].detail)
    check = report.checks[NAMES.index("sandbox_write")]
    assert (check.status, check.detail) == (
        "ok", f"{len(paths)} files and 2 directories writable in the sandbox",
    )
    assert report.capabilities["sandbox_write"] is True
    assert targets == [project.repo if isolation == "in-place" else checkout]
    assert not (targets[0] / ORCH_TMP / "sandbox-write").exists()
    assert_removed(env)


def run_write_probe(args: list[str], *, cwd: Path, env: dict[str, str], timeout_s: float,
                    log_path: Path, **kwargs: Any) -> ProcResult:
    with log_path.open("w", encoding="utf-8") as log:
        result = subprocess.run(args, cwd=cwd, env={**os.environ, **env}, timeout=timeout_s,
                                stdout=log, stderr=subprocess.STDOUT)
    return ProcResult(result.returncode, False, False, 0)


def test_sandbox_write_readonly_file(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    project = env.config.project("demo")
    project.isolation = "in-place"
    readonly = project.repo / "readonly.txt"
    writable = project.repo / "writable.txt"
    for path in (readonly, writable):
        path.write_bytes(b"content")
    git(["add", readonly.name, writable.name], project.repo)
    paths = git(["ls-files", "-z"], project.repo).rstrip("\0").split("\0")
    original = CodexWorker.sandbox_exec
    result: dict[str, Any] = {}

    def sandbox_exec(self: CodexWorker, args: list[str], **kwargs: Any) -> ProcResult:
        if args[1:2] != ["-I"]:
            return original(self, args, **kwargs)
        execution = run_write_probe(args, **kwargs)
        result.update(json.loads(Path(args[-1]).read_text(encoding="utf-8")))
        return execution

    monkeypatch.setattr(CodexWorker, "sandbox_exec", sandbox_exec)
    mode = stat.S_IMODE(readonly.stat().st_mode)
    readonly.chmod(stat.S_IREAD)
    try:
        if os.access(readonly, os.W_OK):
            pytest.skip("Current user can write read-only files")
        report = run_doctor(env.config, "demo", build=False)
    finally:
        readonly.chmod(mode)
    check = report.checks[NAMES.index("sandbox_write")]
    assert check.status == "fail"
    assert readonly.name in check.detail
    assert doctor._SANDBOX_WRITE_REPAIR_HINT in check.detail
    assert report.capabilities["sandbox_write"] is False
    assert result["checked_files"] == len(paths)
    assert result["failed_total"] == 1
    assert result["failures"][0]["kind"] == "file"
    assert result["failures"][0]["error"].startswith("PermissionError: ")
    assert_removed(env)


@pytest.mark.parametrize("timed_out", [False, True])
def test_sandbox_write_no_result(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                 timed_out: bool) -> None:
    original = CodexWorker.sandbox_exec

    def sandbox_exec(self: CodexWorker, args: list[str], **kwargs: Any) -> ProcResult:
        if args[1:2] != ["-I"]:
            return original(self, args, **kwargs)
        start = "sandbox write probe started\n" if timed_out else ""
        kwargs["log_path"].write_text(start + "probe launch log tail\n", encoding="utf-8")
        return ProcResult(None if timed_out else 1, timed_out, False, 0)

    monkeypatch.setattr(CodexWorker, "sandbox_exec", sandbox_exec)
    report = run_doctor(env.config, "demo", build=False)
    check = report.checks[NAMES.index("sandbox_write")]
    assert check.status == "fail"
    assert f"timed_out={timed_out}" in check.detail
    assert "probe launch log tail" in check.detail
    assert ("Python interpreter could not be started in the sandbox" in check.detail) == (not timed_out)
    assert report.capabilities["sandbox_write"] is False
    assert_removed(env)


@pytest.mark.parametrize("key,value,reason", [
    ("sandbox", "danger-full-access", "sandbox is disabled by danger-full-access"),
    ("sandbox_preflight", False, "sandbox preflight is disabled"),
])
def test_sandbox_write_skips_with_preflight(env: PipelineEnv, key: str, value: str | bool,
                                            reason: str) -> None:
    setattr(env.config.project("demo") if key == "sandbox" else env.config.codex, key, value)
    report = run_doctor(env.config, "demo", build=False)
    for name in ("sandbox", "sandbox_write"):
        check = report.checks[NAMES.index(name)]
        assert (check.status, check.detail) == ("skip", reason)
    assert "sandbox_write" not in report.capabilities
    assert_removed(env)


def test_success_persisted_and_removed(env: PipelineEnv) -> None:
    assert load_capabilities(env.config, "demo") is None
    project = env.config.project("demo")
    project.tests = [CommandTest("smoke", '{python} -c "print(456)"')]
    report = run_doctor(env.config, "demo")
    assert statuses(report) == dict(zip(NAMES, ["ok", "ok", "ok", "ok", "ok", "ok", "skip", "ok", "ok", "warn"]))
    assert report.capabilities == {"sandbox_write": True, "sandbox_build": True, "sandbox_tests": True}
    path = capabilities_path(env.config, "demo")
    assert path.parent == env.config.server.data_dir / "capabilities"
    assert path.name == f"demo@{report.host}.json"
    assert json.loads(path.read_text(encoding="utf-8")) == asdict(report)
    assert load_capabilities(env.config, "demo") == asdict(report)
    assert report.with_build and report.covered == onboarding.values(project)
    assert report.worker_version == "codex-cli 0.167.0"
    assert all(check.duration_s is not None for check in report.checks if check.status != "skip")
    assert_removed(env)
    quick = run_doctor(env.config, "demo", build=False)
    assert not quick.with_build and quick.covered == report.covered
    assert load_capabilities(env.config, "demo")["capabilities"] == {
        "sandbox_write": True, "sandbox_build": None, "sandbox_tests": None,
    }


@pytest.mark.parametrize("only_requested", [False, True])
def test_requested_checks_not_probed(env: PipelineEnv, only_requested: bool) -> None:
    project = env.config.project("demo")
    project.build = None
    project.checks = [CheckSpec("balance", '{python} -c "raise SystemExit(1)"', run="requested")]
    if not only_requested:
        project.checks.append(CheckSpec("unit", '{python} -c "print(123)"'))
    report = run_doctor(env.config, "demo")
    sandbox, host = report.checks[5:7]
    for entry in (sandbox, host):
        assert "Requested checks not probed: balance" in entry.detail
        assert "balance: fail" not in entry.detail
    assert host.status == "skip"
    if only_requested:
        assert sandbox.status == "skip" and "sandbox_checks" not in report.capabilities
    else:
        assert sandbox.status == "ok" and "unit: ok" in sandbox.detail


def test_configured_checks_enable_auto_validation(env: PipelineEnv) -> None:
    project = env.config.project("demo")
    project.build = None
    script = env.root / "environment.py"
    script.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "assert Path.cwd() == Path(sys.argv[1]) / '.orch-tmp'\n"
        "assert Path(os.environ['TEMP']) == Path.cwd() == Path(os.environ['TMP'])\n"
        "assert os.environ['VSLANG'] == '1033'\n"
        "assert os.environ['MSBUILDDISABLENODEREUSE'] == '1'\n", encoding="utf-8",
    )
    project.checks = [
        CheckSpec("compile", f'{{python}} "{script}" {{worktree}}', cwd=ORCH_TMP, parser="msbuild"),
        CheckSpec("smoke", '{python} -c "print(123)"'),
    ]
    report = run_doctor(env.config, "demo")
    assert [entry.name for entry in report.checks] == [*NAMES[:5], "sandbox_checks", "host_checks", "artifacts", "remaining_quota"]
    sandbox, host = report.checks[5:7]
    assert sandbox.status == "ok" and host.status == "skip"
    assert "compile: ok (exit=0" in sandbox.detail and "smoke: ok (exit=0" in sandbox.detail
    assert report.capabilities == {"sandbox_write": True, "sandbox_checks": True}
    assert resolve_validation_mode(env.config, project, report.worker) == "agent+verify"
    assert_removed(env)


@pytest.mark.parametrize("host_ok", [True, False])
def test_configured_checks_continue_only_in_sandbox(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                                    host_ok: bool) -> None:
    project = env.config.project("demo")
    project.build = None
    script = env.root / "diagnostics.py"
    script.write_text(
        "import os\n"
        "from pathlib import Path\n"
        f"if not {host_ok} or Path(os.environ['TEMP']).name == '.orch-tmp':\n"
        "    for i in range(6): print(f'src.ts(1,2): error TS{i}: broken')\n", encoding="utf-8",
    )
    project.checks = [
        CheckSpec("first", '{python} -c "print(123)"', exclusive=True),
        CheckSpec("second", f'{{python}} "{script}"', parser="tsc", exclusive=True),
        CheckSpec("third", '{python} -c "print(456)"'),
    ]
    lock = Mock(wraps=doctor.FileLock)
    monkeypatch.setattr(doctor, "FileLock", lock)
    report = run_doctor(env.config, "demo")
    sandbox, host = report.checks[5:7]
    assert sandbox.status == "fail" and report.capabilities["sandbox_checks"] is False
    second = sandbox.detail.index("second: fail (exit=0")
    assert sandbox.detail.index("first: ok") < second < sandbox.detail.index("third: ok")
    assert "TS4: broken" in sandbox.detail and "TS5" not in sandbox.detail
    assert list(report.failed_commands["sandbox_checks"]) == ["second"]
    assert "TS4: broken" in report.failed_commands["sandbox_checks"]["second"]
    assert host.status == ("ok" if host_ok else "fail")
    assert ("second: ok" if host_ok else "second: fail") in host.detail
    assert ("third: ok" in host.detail) == host_ok
    assert lock.call_count == 2
    assert resolve_validation_mode(env.config, project, report.worker) == "orchestrator"
    assert_removed(env)


@pytest.mark.parametrize("reason", ["disabled by --no-build", "no checks configured", "worktree unavailable",
                                    "unsupported", "sandbox unavailable"])
def test_configured_checks_skips(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    project = env.config.project("demo")
    project.build = None
    project.checks = [] if reason == "no checks configured" else [CheckSpec("unit", '{python} -c "print(123)"')]
    if reason == "worktree unavailable":
        project.base_branch = "missing"
    elif reason == "unsupported":
        monkeypatch.setattr(CodexWorker, "supports_sandbox_exec", lambda self: False)
    elif reason == "sandbox unavailable":
        monkeypatch.setenv("FAKE_CODEX_PREFLIGHT_FAIL", "1")
    report = run_doctor(env.config, "demo", build=reason != "disabled by --no-build")
    probes = {entry.name: entry for entry in report.checks}
    assert probes["sandbox_checks"].status == "skip"
    assert "sandbox_checks" not in report.capabilities
    if reason in ("unsupported", "sandbox unavailable"):
        assert probes["host_checks"].status == "ok"
    else:
        assert probes["host_checks"].status == "skip"
        assert probes["sandbox_checks"].detail == probes["host_checks"].detail == reason
    assert_removed(env)


@pytest.mark.parametrize("host_ok", [True, False])
def test_sandbox_failure_host_fallback(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                                      host_ok: bool) -> None:
    monkeypatch.setenv("FAKE_CODEX_SANDBOX_FAIL", "1")
    if not host_ok:
        env.config.project("demo").build = BuildSpec('{python} -c "raise SystemExit(2)"')
    report = run_doctor(env.config, "demo")
    checks = statuses(report)
    assert checks["sandbox_build"] == "fail"
    assert checks["host_build"] == ("ok" if host_ok else "fail")
    assert checks["sandbox_tests"] == "skip"
    assert report.capabilities["sandbox_build"] is False
    assert_removed(env)


def test_sandbox_preflight_failure(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env.config.codex.sandbox_repair_hint = "Repair the worker installation"
    env.config.project("demo").tests = [CommandTest("smoke", '{python} -c "print(456)"')]
    monkeypatch.setenv("FAKE_CODEX_PREFLIGHT_FAIL", "1")
    report = run_doctor(env.config, "demo")
    checks = {check.name: check for check in report.checks}
    preflight = report.checks[0]
    assert preflight.name == "sandbox" and preflight.status == "fail"
    assert "Sandbox users missing or incompatible" in preflight.detail
    assert "Repair the worker installation" in preflight.detail
    for name in ("sandbox_write", "sandbox_build", "sandbox_tests"):
        assert (checks[name].status, checks[name].detail) == ("skip", "sandbox unavailable")
    assert checks["host_build"].status == "ok"
    assert report.capabilities == {"sandbox_build": None, "sandbox_tests": None}
    assert_removed(env)


def test_default_temp_denied_still_builds_with_redirect(env: PipelineEnv,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_DENY_TEMP", "1")
    # Doctor always measures with a worktree-local TEMP, even when workers opt out.
    env.config.project("demo").worker_temp = "inherit"
    report = run_doctor(env.config, "demo")
    assert statuses(report)["sandbox_build"] == "ok"
    assert report.capabilities["sandbox_build"] is True
    assert_removed(env)


def test_artifacts_and_keep_worktree(env: PipelineEnv) -> None:
    script = env.root / "artifacts.py"
    script.write_text(
        "from pathlib import Path\n"
        "Path('out/nested').mkdir(parents=True)\n"
        "for i in range(7): Path(f'out/nested/{i}.bin').write_bytes(b'x')\n"
        "Path('single.bin').write_bytes(b'x')\n"
        "Path('.gitignore').write_text('*.ignored', encoding='utf-8')\n"
        "Path('file.ignored').write_bytes(b'x')\n"
        "Path('.orch-tmp/temp.bin').write_bytes(b'x')\n", encoding="utf-8",
    )
    env.config.project("demo").build = BuildSpec(f'{{python}} "{script}"', error_parser="none")
    report = run_doctor(env.config, "demo", keep_worktree=True)
    assert statuses(report)["artifacts"] == "warn"
    assert report.artifact_suggestions == [".gitignore", "out/", "single.bin"]
    project = env.config.project("demo")
    path = Path(report.checks[NAMES.index("worktree")].detail)
    assert path.is_dir() and (path / "out/nested/0.bin").exists()
    branch = f"orch/{path.name}"
    assert git(["branch", "--list", branch], project.repo).strip()
    remove_worktree(open_worktree(project.repo, path, branch,
                                 git(["rev-parse", "main"], project.repo).strip()))
    git(["branch", "-D", "--", branch], project.repo)


def test_suggestion_limit() -> None:
    suggestions = doctor._suggestions([f"file-{i:03}.bin" for i in range(70)] +
                                      [f"objects/{i}.bin" for i in range(6)])
    assert len(suggestions) == 50
    assert suggestions == sorted(suggestions)


@pytest.mark.parametrize("limits,readable", [
    ({"primary": {"usedPercent": 17, "resetsAt": 1800000000}}, True),
    ({"primary": {"usedPercent": 100, "resetsAt": None}}, False),
    ({"credits": {"balance": "2.50"}}, False),
    (None, False),
])
def test_remaining_quota_probe(env: PipelineEnv, limits: dict | None, readable: bool) -> None:
    env.config.codex.env["FAKE_CODEX_RATE_LIMITS"] = json.dumps(limits)
    report = run_doctor(env.config, "demo", build=False)
    probe = next(check for check in report.checks if check.name == "remaining_quota")
    if readable:
        assert probe.status == "ok" and "readable" in probe.detail
    else:
        assert probe.status == "warn" and "credits may be spent" in probe.detail
    assert "demo-private-detail" not in capabilities_path(env.config, "demo").read_text(encoding="utf-8")


def test_profile_override(env: PipelineEnv) -> None:
    env.config.workers["other"] = replace(env.config.codex, name="other")
    env.config.profiles["deep"] = replace(env.config.profile("deep"), worker="other")
    report = run_doctor(env.config, "demo", profile="deep", build=False)
    assert report.worker == "other"
    assert report.worker_version == "codex-cli 0.167.0"


def test_cwd_and_placeholders(env: PipelineEnv) -> None:
    project = env.config.project("demo")
    project.worktree_root = env.root / "worktrees with spaces"
    subdir = project.repo / "subdir"
    subdir.mkdir()
    (subdir / "check.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "root = Path(sys.argv[1])\n"
        "assert Path.cwd() == root / 'subdir'\n"
        "assert Path(os.environ['TEMP']) == root / '.orch-tmp'\n"
        "assert os.environ['TMP'] == os.environ['TEMP']\n"
        "assert Path(os.environ['TEMP']).is_dir()\n", encoding="utf-8",
    )
    git(["add", "subdir"], project.repo)
    git(["commit", "-m", "probe cwd"], project.repo)
    command = '{python} check.py {worktree}'
    project.build = BuildSpec(command, cwd="subdir", error_parser="none")
    project.tests = [CommandTest("cwd", command, cwd="subdir")]
    report = run_doctor(env.config, "demo")
    assert report.capabilities["sandbox_build"] is True
    assert report.capabilities["sandbox_tests"] is True
    assert_removed(env)


@pytest.mark.parametrize("no_crash,timeout_pass,command,forbid,expected", [
    (True, True, "raise SystemExit(3)", [], False),
    (False, True, "raise SystemExit(3)", [], True),
    (True, True, "print('Exception')", ["Exception"], False),
    (True, True, "import time; time.sleep(30)", [], True),
    (True, False, "import time; time.sleep(30)", [], False),
])
def test_test_pass_rules(env: PipelineEnv, no_crash: bool, timeout_pass: bool,
                         command: str, forbid: list[str], expected: bool) -> None:
    project = env.config.project("demo")
    # Only the sleep cases should hit the timeout; a 0.4 s limit on the others made them
    # time out under load (python startup via the .cmd fake) and flip to "pass".
    timeout = 0.4 if "sleep" in command else 30
    project.tests = [CommandTest("smoke", f'{{python}} -c "{command}"', timeout_sec=timeout,
                                 timeout_is_pass=timeout_pass, pass_if=PassIf(no_crash, forbid)),
                     CommandTest("second", '{python} -c "print(123)"')]
    report = run_doctor(env.config, "demo")
    assert report.capabilities["sandbox_tests"] is expected
    if forbid:
        assert "Exception" in report.failed_commands["sandbox_tests"]["smoke"]
    assert "second: ok" in report.checks[NAMES.index("sandbox_tests")].detail
    assert_removed(env)


def test_msbuild_environment_and_parsed_errors(env: PipelineEnv) -> None:
    script = env.root / "msbuild.py"
    script.write_text(
        "import os\n"
        "assert os.environ['VSLANG'] == '1033'\n"
        "assert os.environ['MSBUILDDISABLENODEREUSE'] == '1'\n"
        "print('source.cpp(1): error C1234: broken')\n", encoding="utf-8",
    )
    env.config.project("demo").build = BuildSpec(f'{{python}} "{script}"')
    report = run_doctor(env.config, "demo")
    assert statuses(report)["sandbox_build"] == statuses(report)["host_build"] == "fail"
    detail = report.checks[NAMES.index("sandbox_build")].detail
    assert "C1234" in detail and "exit=0" in detail


@pytest.mark.parametrize("failure", ["version", "repo", "unsupported", "no_build"])
def test_missing_prerequisites(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    if failure == "version":
        monkeypatch.setattr(CodexWorker, "version", lambda self: None)
    elif failure == "repo":
        env.config.project("demo").base_branch = "missing"
    elif failure == "unsupported":
        monkeypatch.setattr(CodexWorker, "supports_sandbox_exec", lambda self: False)
    else:
        env.config.project("demo").build = None
    report = run_doctor(env.config, "demo")
    checks = statuses(report)
    if failure == "version":
        assert checks["worker_version"] == "fail"
    else:
        assert report.capabilities["sandbox_build"] is None
        assert checks["sandbox_build"] == "skip"
    if failure == "unsupported":
        assert checks["host_build"] == "ok"
        assert report.checks[NAMES.index("sandbox_write")].detail == report.checks[0].detail
    elif failure == "repo":
        assert checks["repo"] == "fail" and checks["worktree"] == "skip"
        assert checks["sandbox_write"] == "skip"
        assert report.checks[NAMES.index("sandbox_write")].detail == "worktree unavailable"
    assert_removed(env)


def test_worker_without_codex_config_skips_preflight(env: PipelineEnv,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    worker = CodexWorker(env.config.workers.pop("codex"))
    monkeypatch.setattr(doctor, "get_worker", lambda config, profile: worker)
    checks = statuses(run_doctor(env.config, "demo"))
    assert checks["sandbox"] == "skip" and checks["sandbox_build"] == "ok"
    assert_removed(env)


def test_abort_and_interrupt_cleanup(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(CodexWorker, "sandbox_exec", interrupt)
    abort = threading.Event()
    report = run_doctor(env.config, "demo", abort=abort)
    assert abort.is_set()
    assert statuses(report)["sandbox"] == "fail"
    assert all(check.status == "skip" for check in report.checks[1:])
    assert_removed(env)
    report = run_doctor(env.config, "demo", abort=abort)
    assert all(check.status == "skip" for check in report.checks)


def test_report_load_bom_and_invalid(env: PipelineEnv) -> None:
    path = capabilities_path(env.config, "demo")
    path.parent.mkdir(parents=True)
    path.write_text('\ufeff{"capabilities": {"sandbox_build": true}}', encoding="utf-8")
    assert load_capabilities(env.config, "demo") == {"capabilities": {"sandbox_build": True}}
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(DoctorError, match="demo@"):
        load_capabilities(env.config, "demo")


@pytest.mark.parametrize("json_output", [True, False])
def test_cli_no_build(env: PipelineEnv, capsys: pytest.CaptureFixture[str], json_output: bool) -> None:
    argv = ["--config", str(env.config.path), "doctor", "demo", "--no-build", "--profile", "deep"]
    if json_output:
        argv.append("--json")
    assert main(argv) == 0
    output = capsys.readouterr().out
    if json_output:
        report = json.loads(output)
        assert all(check["status"] == "skip" for check in
                   report["checks"][NAMES.index("sandbox_build"):NAMES.index("remaining_quota")])
        assert report["checks"][-1]["status"] == "warn" and "credits may be spent" in report["checks"][-1]["detail"]
        assert report["capabilities"] == {"sandbox_write": True, "sandbox_build": None, "sandbox_tests": None}
    else:
        assert "CHECK\tSTATUS\tDURATION\tDETAIL" in output
        assert "Capabilities:" in output
    assert_removed(env)


def test_cli_failure(env: PipelineEnv, capsys: pytest.CaptureFixture[str]) -> None:
    data = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    data["projects"]["demo"]["build"] = {"cmd": '{python} -c "raise SystemExit(2)"'}
    env.config.path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert main(["--config", str(env.config.path), "doctor", "demo", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["capabilities"]["sandbox_build"] is False
    assert_removed(env)


def test_cli_sigint_cleans_up(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch,
                              capsys: pytest.CaptureFixture[str]) -> None:
    data = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    data["projects"]["demo"]["build"] = {"cmd": '{python} -c "import time; time.sleep(30)"'}
    env.config.path.write_text(yaml.safe_dump(data), encoding="utf-8")
    original = CodexWorker.sandbox_exec
    previous = signal.getsignal(signal.SIGINT)

    def interrupt(self: CodexWorker, *args: Any, **kwargs: Any) -> Any:
        signal.raise_signal(signal.SIGINT)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(CodexWorker, "sandbox_exec", interrupt)
    assert main(["--config", str(env.config.path), "doctor", "demo", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert all(check["status"] == "skip" for check in report["checks"][1:])
    assert signal.getsignal(signal.SIGINT) == previous
    assert_removed(env)


@pytest.mark.parametrize("prepare", [True, False])
def test_git_without_attr_source(env: PipelineEnv, monkeypatch: pytest.MonkeyPatch, prepare: bool) -> None:
    project = env.config.project("demo")
    if prepare:
        project.prepare = [PrepareSpec("demo")]
    probes: list[str] = []

    def old_git(args: list[str], cwd: Path) -> str:
        if args[0].startswith("--attr-source="):
            probes.append(args[0])
            raise WorktreeError("unknown option")
        return git(args, cwd)

    monkeypatch.setattr(doctor, "git", old_git)
    report = run_doctor(env.config, "demo", build=False)
    repo = next(entry for entry in report.checks if entry.name == "repo")
    if prepare:
        assert probes == ["--attr-source=HEAD"]
        assert repo.status == "fail" and "prepare requires Git" in repo.detail
        assert "--attr-source" in repo.detail and "Upgrade Git" in repo.detail
    else:
        assert repo.status == "ok" and not probes
        assert all(entry.status != "fail" for entry in report.checks)


@pytest.mark.parametrize("mode", ["ok", "fail", "legacy", "disabled"])
def test_prepare_probe(env: PipelineEnv, mode: str) -> None:
    project = env.config.project("demo")
    configure_install(env)
    if mode == "legacy":
        project.checks = None
    else:
        project.build = None
    if mode in ("fail", "legacy"):
        project.prepare = [PrepareSpec('{python} -c "raise SystemExit(2)"')]
    report = run_doctor(env.config, "demo", build=mode != "disabled")
    checks = {entry.name: entry for entry in report.checks}
    assert list(checks)[3:5] == ["worktree", "prepare"]
    if mode == "ok":
        assert checks["prepare"].status == checks["sandbox_checks"].status == "ok"
    elif mode == "disabled":
        assert checks["prepare"].status == "skip" and "--no-build" in checks["prepare"].detail
    else:
        assert checks["prepare"].status == "fail"
        names = ["sandbox_build", "host_build", "sandbox_tests"] if mode == "legacy" else [
            "sandbox_checks", "host_checks"]
        for name in names:
            assert checks[name].status == "skip" and checks[name].detail == "prepare failed"
    assert_removed(env)


def test_build_requires_current_approval(pipeline_env: PipelineEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from orch import onboarding
    from orch.config import load_config

    env = pipeline_env
    monkeypatch.setenv("ORCH_HOME", str(env.root))
    onboarding.record_approval(env.config, env.config.project("demo"))
    data = yaml.safe_load(env.config.path.read_text(encoding="utf-8"))
    data["projects"]["demo"]["checks"] = [{"name": "types", "cmd": "demo"}]
    env.config.path.write_text(yaml.safe_dump(data), encoding="utf-8")
    changed = load_config(env.config.path)
    worker = Mock(side_effect=AssertionError("worker started"))
    with monkeypatch.context() as blocked:
        blocked.setattr(doctor, "get_worker", worker)
        with pytest.raises(onboarding.CommandsNotApproved, match="checks"):
            run_doctor(changed, "demo")
    assert run_doctor(changed, "demo", build=False).checks
    onboarding.record_approval(changed, changed.project("demo"))
    onboarding.require_approved(changed, changed.project("demo"))
