import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from orch import cli, home, programs
from orch.config import AntigravityConfig, CodexConfig, load_config
from orch.workers.antigravity import build_args
from orch.worktree import git


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    git_exe = programs.require("git.exe" if os.name == "nt" else "git")
    require = programs.require
    monkeypatch.setattr(programs, "require", lambda name, env=None:
                        git_exe if name in {"git", "git.exe"} else require(name, env))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("ORCH_CONFIG", raising=False)
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setattr(cli, "__file__", str(tmp_path / "source/src/orch/cli.py"))
    return tmp_path


def test_lookup_order(isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["progress"]) == 2
    assert "orch init" in capsys.readouterr().err
    path = home.create_home_config()
    assert path == isolated / "home/orch.yaml"
    assert cli._default_config_path() == path
    source = isolated / "source/orch.yaml"
    source.parent.mkdir()
    source.touch()
    assert cli._default_config_path() == source
    monkeypatch.setattr(cli, "__file__", str(isolated / "source/site-packages/orch/cli.py"))
    assert cli._default_config_path() == path
    local = isolated / "orch.yaml"
    local.touch()
    assert cli._default_config_path().resolve() == local
    monkeypatch.delenv("ORCH_HOME")
    assert home.home_config_path() == isolated / ".orch/orch.yaml"


@pytest.mark.parametrize("installed,worker", [
    ([], "codex"), (["agy"], "antigravity"), (["agy", "codex"], "codex"),
])
def test_create_once(isolated: Path, installed: list[str], worker: str, capsys: pytest.CaptureFixture[str]) -> None:
    directory = isolated / "bin"
    directory.mkdir()
    for name in installed:
        program = directory / (name + ".cmd" if os.name == "nt" else name)
        program.touch(mode=0o755)
    path = home.create_home_config()
    assert ("install" in capsys.readouterr().err.lower()) == (not installed)
    config = load_config(path)
    profile = config.profile("default")
    assert profile.worker == worker and profile.model is profile.effort is None
    assert config.server.data_dir == path.parent
    adapter = config.workers[worker]
    if worker == "antigravity":
        assert isinstance(adapter, AntigravityConfig)
        args = build_args(adapter, profile)
        assert args[0] == "agy" and "--model" not in args and "--effort" not in args
    else:
        assert isinstance(adapter, CodexConfig) and adapter.wrapper == Path("codex")
    other = isolated / "other.yaml"
    other.write_bytes(path.read_bytes())
    assert load_config(other).server.data_dir == isolated / ".orch"
    path.write_text("# custom\nserver: {data_dir: state}\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    original = path.read_bytes()
    assert home.create_home_config() == path and path.read_bytes() == original
    assert load_config(path).server.data_dir == path.parent / "state"


def test_concurrent_creation(isolated: Path) -> None:
    script = """
from orch.home import create_home_config
from orch.config import load_config
import sys
print("ready", flush=True)
sys.stdin.readline()
assert load_config(create_home_config()).profile("default").worker == "codex"
"""
    env = dict(os.environ, PYTHONPATH=str(Path(home.__file__).resolve().parents[1]))
    children = [subprocess.Popen([sys.executable, "-B", "-c", script], env=env,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                for _ in range(2)]
    try:
        for child in children:
            assert child.stdout is not None and child.stdout.readline().strip() == b"ready"
        for child in children:
            assert child.stdin is not None
            child.stdin.write(b"\n")
            child.stdin.flush()
        for child in children:
            _, err = child.communicate(timeout=30)
            assert child.returncode == 0, err
        assert list(home.home_dir().iterdir()) == [home.home_config_path()]
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


def test_registered_and_unregistered(isolated: Path, monkeypatch: pytest.MonkeyPatch,
                                     capsys: pytest.CaptureFixture[str]) -> None:
    repo = isolated / "demo"
    other = isolated / "cpp-app"
    for directory in (repo, other):
        directory.mkdir()
        git(["init"], directory)
        (directory / "orch.yaml").write_text("version: 999\n", encoding="utf-8")
    path = home.create_home_config()
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["projects"] = {"demo": dict(repo=str(repo), base_branch="main", worktree_root="worktrees")}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    capsys.readouterr()
    monkeypatch.chdir(other)
    assert cli._default_config_path().resolve() == other / "orch.yaml"
    assert not capsys.readouterr().err
    monkeypatch.chdir(repo)
    assert cli._default_config_path() == path
    warning = capsys.readouterr().err.splitlines()
    assert len(warning) == 1 and "Ignoring" in warning[0] and str(repo) in warning[0]
    with monkeypatch.context() as no_git:
        no_git.setattr(programs, "require", lambda name, env=None: str(isolated / "missing-git"))
        assert cli._default_config_path() == path
        assert "Ignoring" in capsys.readouterr().err
    monkeypatch.setenv("ORCH_CONFIG", "orch.yaml")
    assert cli.main(["status"]) == 2
    assert "Ignoring" not in capsys.readouterr().err
    assert cli.main(["--config", str(path), "status"]) == 0
    assert not capsys.readouterr().err
