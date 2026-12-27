import os
from pathlib import Path

import pytest

from orch import programs


def make_program(directory: Path, name: str = "demo") -> Path:
    directory.mkdir(exist_ok=True)
    program = directory / (name + ".cmd" if os.name == "nt" else name)
    program.touch(mode=0o755)
    return program


@pytest.mark.skipif(os.name != "nt", reason="Windows PATHEXT")
def test_windows_search_order(tmp_path: Path) -> None:
    first = make_program(tmp_path / "first")
    second = make_program(tmp_path / "second")
    exe = second.with_suffix(".exe")
    exe.touch()
    env = {"Path": f"{first.parent};{second.parent}", "PathExt": ".EXE;.CMD"}
    assert programs.resolve("demo", env) == first
    assert programs.resolve_all("demo", env) == (first, exe, second)
    env["Path"] = f"{second.parent};{first.parent}"
    assert programs.resolve("demo", env) == exe
    env["PathExt"] = ".cmd;.exe"
    assert programs.resolve("demo", env) == second
    assert programs.resolve("demo.EXE", env) == exe
    assert programs.resolve_all("demo.cmd", env) == (second, first)
    assert programs.resolve("demo", {**env, "PathExt": ".BAT"}) is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable bit")
def test_only_executable_files(tmp_path: Path) -> None:
    directory = tmp_path / "demo"
    directory.mkdir()
    skipped = make_program(tmp_path / "first")
    skipped.chmod(0o644)
    selected = make_program(tmp_path / "second")
    path = os.pathsep.join(map(str, [tmp_path, skipped.parent, selected.parent]))
    assert programs.resolve("demo", {"PATH": path}) == selected


def test_skip_current_empty_and_relative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    make_program(tmp_path)
    make_program(tmp_path / "relative")
    monkeypatch.setenv("PATHEXT", ".CMD")
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "relative", ""]))
    assert programs.resolve("demo") is None
    assert programs.resolve_all("demo") == ()


def test_absolute_path_entry_matching_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    program = make_program(tmp_path)
    monkeypatch.chdir(tmp_path)
    env = {"PATH": str(tmp_path), "PATHEXT": ".CMD"}
    assert programs.resolve("demo", env) == program
    assert programs.resolve_all("demo", env) == (program,)


def test_misses_are_not_cached(tmp_path: Path) -> None:
    env = {"PATH": str(tmp_path), "PATHEXT": ".CMD"}
    assert programs.resolve("demo", env) is None
    assert programs.resolve_all("demo", env) == ()
    program = make_program(tmp_path)
    assert programs.resolve("demo", env) == program
    assert programs.resolve_all("demo", env) == (program,)


def test_environment_and_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = make_program(tmp_path / "first")
    second = make_program(tmp_path / "second")
    monkeypatch.setenv("PATH", str(first.parent))
    monkeypatch.setenv("PATHEXT", ".CMD")
    assert programs.resolve("demo") == first
    env = {"PATH": os.pathsep.join(map(str, [second.parent, first.parent, second.parent])), "PATHEXT": ".CMD"}
    assert programs.resolve("demo", env) == second
    assert programs.resolve_all("demo", env) == (second, first)
    assert programs.resolve("demo", {}) is None
    assert programs.resolve("missing-demo", env) is None
    assert programs.resolve("demo") == first


@pytest.mark.parametrize("name", ["./demo", r"tools\demo", "C:demo", "/tools/demo"])
def test_explicit_paths(name: str) -> None:
    assert programs.resolve(name, {"PATH": ""}) == Path(name)
    assert programs.require(name, {"PATH": ""}) == name


def test_repeat_lookup_uses_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    program = make_program(tmp_path)
    env = {"PATH": str(tmp_path), "PATHEXT": ".CMD"}
    assert programs.resolve("demo", env) == program
    monkeypatch.setattr(Path, "is_file", lambda self: pytest.fail("searched PATH twice"))
    assert programs.resolve("demo", env) == program
