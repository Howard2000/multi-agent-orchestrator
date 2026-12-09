from dataclasses import replace
from pathlib import Path
import sys
import threading

import pytest

from orch import proc, runner
from orch.config import BuildSpec, PassIf, TestSpec as Spec


SAMPLE = Path(__file__).parent / "data" / "msbuild_sample.log"
WARNING = "a.cpp(10,2): warning C4244: conversion"


def command(code: str) -> str:
    return '\"{python}\" -c "' + code + '"'


def test_parse_sample() -> None:
    issues = runner.parse_msbuild(SAMPLE.read_text(encoding="utf-8"), Path(r"D:\.orch-wt\T-0007"))
    assert issues == [
        runner.Issue("error", "src/engine/Engine.cpp", 812, 5, "C2065", "'foo': undeclared identifier"),
        runner.Issue("warning", "src/engine/Engine.h", 10, None, "C4244",
                     "'argument': conversion from 'double' to 'int', possible loss of data"),
        runner.Issue("error", "Engine.obj", None, None, "LNK2019",
                     'unresolved external symbol "void __cdecl bar(void)" (?bar@@YAXXZ) referenced in function main'),
        runner.Issue("error", "LINK", None, None, "LNK1104",
                     r"cannot open file 'D:\.orch-wt\T-0007\Code\Build\x64\Debug\App.exe'"),
        runner.Issue("error", r"C:\Program Files\Microsoft Visual Studio\18\Community\MSBuild\Microsoft\VC\v170\Microsoft.CppCommon.targets",
                     254, 5, "MSB8066", "Custom build exited with code 1."),
    ]
    assert issues[0].key() == ("error", "src/engine/engine.cpp", 812, "C2065", "'foo': undeclared identifier")
    assert issues[0].baseline_key() == replace(issues[0], line=900).baseline_key()
    assert runner.parse_msbuild("A.cpp(1): warning C1: hi\na.cpp(1,5): warning C1: hi") == [
        runner.Issue("warning", "A.cpp", 1, None, "C1", "hi")]


def test_format() -> None:
    assert runner.format_issues([
        runner.Issue("error", "a.cpp", 1, 2, "C1", "bad"),
        runner.Issue("warning", "a.h", 3, None, "C2", "warn"),
        runner.Issue("error", "LINK", None, None, "LNK1", "link"),
    ]) == "a.cpp(1,2): error C1: bad\na.h(3): warning C2: warn\nLINK: error LNK1: link"
    assert runner.format_issues([]) == ""


def test_split(tmp_path: Path) -> None:
    exe = tmp_path / "Program Files" / "tool.exe"
    assert runner.split_command(f'"{exe}" "two words"', tmp_path) == [str(exe), "two words"]
    assert runner.split_command("../Build/x64/App.exe -r=test", tmp_path)[0] == str(
        (tmp_path / "../Build/x64/App.exe").resolve())
    assert runner.split_command('"{python}" -V', tmp_path) == [sys.executable, "-V"]
    assert runner.split_command("git status", tmp_path) == ["git", "status"]
    with pytest.raises(runner.RunnerError, match="cmd"):
        runner.split_command('"unterminated', tmp_path)


def test_build_sample(tmp_path: Path) -> None:
    code = f"import pathlib,sys; print(pathlib.Path({str(SAMPLE.resolve())!r}).read_text(encoding='utf-8')); sys.exit(1)"
    result = runner.run_build(BuildSpec(command(code)), tmp_path, tmp_path / "build.log")
    assert not result.ok and result.exit_code == 1
    assert len(result.errors) == 4 and len(result.warnings) == 1
    assert not result.baseline_missing
    assert result.duration_s > 0


def test_build_baselines(tmp_path: Path) -> None:
    build = BuildSpec(command(f"print('{WARNING}')"))
    log = tmp_path / "build.log"
    result = runner.run_build(build, tmp_path, log)
    assert result.ok and result.new_warnings == result.warnings
    baseline = tmp_path / "nested" / "baseline.txt"
    runner.write_warning_baseline(result.warnings * 2, baseline)
    assert baseline.read_text(encoding="utf-8") == "a.cpp|C4244|conversion\n"
    baseline.write_text('\ufeff' + baseline.read_text(encoding="utf-8"), encoding="utf-8")
    build.warning_baseline = str(baseline.relative_to(tmp_path))
    build.cmd = command(f"print('{WARNING.replace('(10,2)', '(20,2)')}'); print('b.cpp: warning C1: new')")
    result = runner.run_build(build, tmp_path, log)
    assert result.ok and [i.file for i in result.new_warnings] == ["b.cpp"]
    assert not result.baseline_missing
    build.warning_baseline = str(tmp_path / "missing.txt")
    result = runner.run_build(build, tmp_path, log)
    assert result.ok and result.baseline_missing and result.new_warnings == []


def test_build_errors_and_no_parser(tmp_path: Path) -> None:
    build = BuildSpec(command("print('a.cpp: error C1: broken')"))
    assert not runner.run_build(build, tmp_path, tmp_path / "a.log").ok
    build.error_parser = "none"
    build.cmd = command("import sys; print('a.cpp: error C1: broken'); sys.exit(1)")
    result = runner.run_build(build, tmp_path, tmp_path / "a.log")
    assert not result.ok and result.errors == []
    assert "broken" in runner.log_tail(result.log_path)


def test_build_timeout(tmp_path: Path) -> None:
    result = runner.run_build(BuildSpec(command("import time; time.sleep(20)"), timeout_min=0.005),
                              tmp_path, tmp_path / "timeout.log")
    assert result.timed_out and not result.ok and not result.aborted


@pytest.mark.parametrize("code,no_crash,ok,crashed,hits", [
    ("print('ok')", True, True, False, []),
    ("import sys; sys.exit(2)", True, False, True, []),
    ("import sys; sys.exit(2)", False, True, False, []),
    ("print('Exception')", True, False, False, ["Exception"]),
    ("import sys; sys.stderr.buffer.write('崩溃'.encode('utf-8'))", True, False, False, ["崩溃"]),
])
def test_test_results(tmp_path: Path, code: str, no_crash: bool, ok: bool,
                      crashed: bool, hits: list[str]) -> None:
    spec = Spec("smoke", command(code), pass_if=PassIf(no_crash, ["Exception", "崩溃"]))
    result = runner.run_test(spec, tmp_path, tmp_path / "test.log")
    assert (result.ok, result.crashed, result.forbidden_hits) == (ok, crashed, hits)


@pytest.mark.parametrize("timeout_pass,forbidden,expected", [(True, False, True), (False, False, False), (True, True, False)])
def test_test_timeout(tmp_path: Path, timeout_pass: bool, forbidden: bool, expected: bool) -> None:
    spec = Spec("smoke", command("import time; print('bad', flush=True); time.sleep(20)"),
                timeout_sec=0.5, timeout_is_pass=timeout_pass,
                pass_if=PassIf(log_forbid=["bad"] if forbidden else []))
    result = runner.run_test(spec, tmp_path, tmp_path / "test.log")
    assert result.timed_out and not result.crashed and result.ok == expected


def test_abort(tmp_path: Path) -> None:
    abort = threading.Event()
    abort.set()
    cmd = command("import time; time.sleep(20)")
    build = runner.run_build(BuildSpec(cmd), tmp_path, tmp_path / "build.log", abort=abort)
    test = runner.run_test(Spec("smoke", cmd), tmp_path, tmp_path / "test.log", abort=abort)
    assert build.aborted and not build.ok
    assert test.aborted and not test.ok and not test.crashed
    assert runner.run_tests([Spec("smoke", cmd)], tmp_path, tmp_path, 1, abort=abort) == []


def test_suite(tmp_path: Path) -> None:
    specs = [Spec("fail", command("import sys; sys.exit(1)")), Spec("pass", command("print('ok')"))]
    assert len(runner.run_tests(specs, tmp_path, tmp_path / "logs", 2)) == 1
    results = runner.run_tests(specs, tmp_path, tmp_path / "logs", 3, stop_on_fail=False)
    assert [r.ok for r in results] == [False, True]
    assert results[1].log_path == tmp_path / "logs" / "r3.test.pass.log"


def test_worktree_and_env(tmp_path: Path) -> None:
    (tmp_path / "nested").mkdir()
    code = "import os,pathlib; assert os.environ['VSLANG']=='1033'; assert os.environ['MSBUILDDISABLENODEREUSE']=='1'; assert pathlib.Path.cwd().name=='nested'"
    script = tmp_path / "check.py"
    script.write_text(code, encoding="utf-8")
    result = runner.run_build(BuildSpec('"{python}" "{worktree}/check.py"', cwd="nested"),
                              tmp_path, tmp_path / "env.log")
    assert result.ok


def test_pipe_left_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(args: list[str], **kwargs: object) -> proc.ProcResult:
        kwargs["stderr_path"].write_bytes(b"LINK : error LNK1: stderr failure\xff")
        return proc.ProcResult(0, False, False, 0.1, pipe_left_open=True)
    monkeypatch.setattr(proc, "run_streaming", fake)
    result = runner.run_build(BuildSpec("fake"), tmp_path, tmp_path / "fake.log")
    assert not result.ok and result.errors[0].msg == "stderr failure\ufffd"


def test_tail(tmp_path: Path) -> None:
    path = tmp_path / "log"
    path.write_text("\ufeffone\ntwo\nthree\n", encoding="utf-8")
    assert runner.log_tail(path, 2) == "two\nthree\n"
    assert runner.log_tail(path, 0) == ""
    assert runner.log_tail(path) == "one\ntwo\nthree\n"


def test_placeholders_with_spaces_are_quoted(tmp_path, monkeypatch):
    import sys
    from orch import runner

    fake = r"C:\Program Files\Py 3\python.exe"
    monkeypatch.setattr(sys, "executable", fake)
    worktree = tmp_path / "wt with space"
    args = runner.split_command(runner.expand('{python} -c "print(1)" {worktree}', worktree), worktree)
    assert args == [fake, "-c", "print(1)", str(worktree)]
