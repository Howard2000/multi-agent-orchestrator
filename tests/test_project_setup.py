import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from orch import cli, project_setup as setup
from orch.config import ConfigError, load_config
from orch.doctor import Check, DoctorReport
from orch.worktree import git


@pytest.fixture
def identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n name = Test User\n email = test@example.invalid\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "orch.yaml"
    path.write_text("# keep this comment\nversion: 1\nserver: {data_dir: state}\ncodex: {wrapper: codex}\n"
                    "profiles: {default: {model: model, effort: low}}\nprojects: {}\n", encoding="utf-8")
    return path


def test_inspect_repo(tmp_path: Path, identity: None) -> None:
    assert not setup.inspect_repo(tmp_path).is_git
    repo = setup.create_empty_repo(tmp_path, "app", "feature")
    git(["branch", "main"], repo)
    git(["branch", "master"], repo)
    nested = repo / "src"
    nested.mkdir()
    info = setup.inspect_repo(nested)
    assert info.root == repo and info.is_git and not info.dirty
    assert info.branches == ["feature", "main", "master"]
    assert info.current == info.default_branch == "feature"
    (repo / "new").touch()
    git(["checkout", "--detach"], repo)
    info = setup.inspect_repo(repo)
    assert info.current is None and info.default_branch == "main" and info.dirty
    git(["branch", "-D", "main"], repo)
    assert setup.inspect_repo(repo).default_branch == "master"
    git(["branch", "-D", "master"], repo)
    assert setup.inspect_repo(repo).default_branch == "feature"


@pytest.mark.parametrize("found", [False, True])
def test_msbuild(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: bool) -> None:
    folder = tmp_path / "source"
    folder.mkdir()
    (folder / "App Name.sln").touch()
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("PATHEXT", ".EXE")
    monkeypatch.chdir(folder)
    (folder / "vswhere.exe").touch(mode=0o755)
    exe = tmp_path / "vswhere.exe"
    msbuild = tmp_path / "Visual Studio" / "MSBuild.exe"
    if found:
        exe.touch(mode=0o755)
        def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            assert Path(args[0]) == exe
            assert args[1:6] == ["-latest", "-requires", "Microsoft.Component.MSBuild", "-find",
                                 r"MSBuild\**\Bin\MSBuild.exe"]
            return subprocess.CompletedProcess(args, 0, str(msbuild) + "\n", "")
        monkeypatch.setattr(subprocess, "run", run)
    guess, = setup.detect_build(tmp_path)
    assert guess.system == "msbuild" and not guess.tests and guess.note == "add a smoke test"
    prefix = f'"{msbuild}"' if found else "msbuild"
    assert guess.build["cmd"] == prefix + ' "source/App Name.sln" /p:Configuration=Debug /p:Platform=x64 /m /v:minimal /nologo'
    assert guess.build["error_parser"] == "msbuild"


def test_detection(tmp_path: Path) -> None:
    assert setup.detect_build(tmp_path) == [setup.BuildGuess("none")]
    for marker in ("CMakeLists.txt", "pyproject.toml", "package.json", "Cargo.toml", "go.mod"):
        (tmp_path / marker).touch()
    guesses = setup.detect_build(tmp_path)
    assert [g.system for g in guesses] == ["cmake", "python", "node", "cargo", "go"]
    cmake, python, node, cargo, go = guesses
    shell = "cmd /c" if os.name == "nt" else "sh -c"
    assert cmake.build["cmd"] == shell + ' "cmake -S . -B build && cmake --build build"'
    assert cmake.tests[0]["cmd"] == "ctest --test-dir build --output-on-failure"
    assert python.build is None and python.tests[0]["cmd"] == "python -m pytest -q"
    assert node.build is None and node.tests[0]["cmd"] == "npm test"
    assert (cargo.build["cmd"], cargo.tests[0]["cmd"]) == ("cargo build", "cargo test")
    assert (go.build["cmd"], go.tests[0]["cmd"]) == ("go build ./...", "go test ./...")
    (tmp_path / "uv.lock").touch()
    (tmp_path / "package.json").write_text('{"scripts":{"build":"build-tool"}}', encoding="utf-8-sig")
    for marker, cmd in (("yarn.lock", "yarn test"), ("pnpm-lock.yaml", "pnpm test")):
        (tmp_path / marker).touch()
        _, python, node, _, _ = setup.detect_build(tmp_path)
        assert python.tests[0]["cmd"] == "uv run pytest -q"
        assert node.build["cmd"] == "npm run build" and node.tests[0]["cmd"] == cmd


def test_snippet_and_scaffold(config_path: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").touch()
    snippet = setup.project_snippet("app", repo, "main", setup.detect_build(repo)[0],
                                    sandbox="workspace-write", exclusive_tests=False)
    assert snippet == dict(repo=repo.as_posix(), base_branch="main", worktree_root=(tmp_path / ".orch-wt").as_posix(),
                           standing_rules="rules/app.md", tests=[dict(name="python", cmd="python -m pytest -q")])
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["projects"]["app"] = dict(**snippet, planning_dir="planning")
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    created = setup.scaffold_planning(config_path, "app")
    tasks, progress, plan, rules = created
    assert tasks == tmp_path / "planning/tasks/app" and tasks.is_dir() and progress.is_dir()
    assert yaml.safe_load(plan.read_text(encoding="utf-8")) == dict(project="app", milestones=[], tasks=[])
    rules.write_text("mine", encoding="utf-8")
    assert setup.scaffold_planning(config_path, "app") == [] and rules.read_text(encoding="utf-8") == "mine"


def test_empty_repo(tmp_path: Path, identity: None, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "app").mkdir()
    repo = setup.create_empty_repo(tmp_path, "app")
    assert git(["log", "-1", "--pretty=%s"], repo).strip() == "Initial commit"
    assert set(git(["ls-files"], repo).splitlines()) == {".gitignore", "README.md"}
    with pytest.raises(ConfigError, match="empty directory"):
        setup.create_empty_repo(tmp_path, "app")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "missing"))
    with pytest.raises(ConfigError, match=r"user.name and user.email"):
        setup.create_empty_repo(tmp_path, "another")
    assert not (tmp_path / "another").exists()


def test_cli(config_path: Path, tmp_path: Path, identity: None, monkeypatch: pytest.MonkeyPatch,
             capsys: pytest.CaptureFixture) -> None:
    pytest.importorskip("ruamel.yaml")
    from orch.config_doc import ConfigDoc
    from orch.tui.config_doc import ConfigDoc as Reexport
    assert ConfigDoc is Reexport
    original = config_path.read_bytes()
    prefix = ["--config", str(config_path), "project"]
    new = [*prefix, "new", "app", "--path", str(tmp_path), "--branch", "trunk", "--doctor", "none"]
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli.main(new) == 2 and "--yes" in capsys.readouterr().err
    assert not (tmp_path / "app").exists() and original == config_path.read_bytes()
    for args in (new, [*prefix, "add", "demo", "--repo", str(tmp_path)]):
        assert cli.main([*args, "--yes"]) == 2
        assert "approvals.allow_yes" in capsys.readouterr().err
        assert config_path.read_bytes() == original
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(text.replace("projects:", "approvals: {allow_yes: true}\nprojects:"), encoding="utf-8")
    original = config_path.read_bytes()
    assert cli.main([*new, "--yes", "--test", "missing-command"]) == 2
    assert not (tmp_path / "app").exists()
    assert cli.main([*new, "--yes", "--json"]) == 0
    project = json.loads(capsys.readouterr().out)
    assert project["snippet"]["base_branch"] == "trunk"
    assert (tmp_path / "plans/app.yaml").is_file()
    assert [p.read_bytes() for p in (tmp_path / "state/backups").iterdir()] == [original]
    assert config_path.read_bytes().startswith(original.split(b"projects:")[0])
    repo = tmp_path / "app"
    (repo / "pyproject.toml").touch()
    def doctor(config: object, name: str, *, build: bool) -> DoctorReport:
        assert not build
        return DoctorReport(name, "", "", "", None, [Check("fake check", "fail", "detail")], {}, [])
    monkeypatch.setattr(cli, "run_doctor", doctor)
    add = [*prefix, "add", "other", "--repo", str(repo), "--yes", "--no-scaffold"]
    assert cli.main([*add, "--base", "absent"]) == 2
    assert cli.main([*add, "--build", ""]) == 2
    assert cli.main([*add, "--build", "never-run", "--test", "manual=never-run either"]) == 3
    assert "fake check\tfail" in capsys.readouterr().out
    added = load_config(config_path).project("other")
    assert added.tests[0].name == "manual" and added.build.cmd == "never-run"
    assert not (tmp_path / "rules/other.md").exists()
    assert cli.main(add) == 2 and "already configured" in capsys.readouterr().err


def test_lazy_dependencies(config_path: Path, tmp_path: Path, identity: None) -> None:
    with config_path.open("a", encoding="utf-8") as output:
        output.write("approvals: {allow_yes: true}\n")
    script = """
import sys
class Block:
    def find_spec(self, fullname, *args):
        if fullname.split('.')[0] in ('textual', 'ruamel'):
            raise ModuleNotFoundError(fullname, name=fullname)
sys.meta_path.insert(0, Block())
from orch.cli import main
from orch.config_doc import ConfigDoc
sys.exit(main(sys.argv[1:]))
"""
    p = subprocess.run([sys.executable, "-c", script, "--config", str(config_path), "project", "new", "app",
                        "--path", str(tmp_path), "--yes"], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 2
    assert p.stderr.strip() == "orch project needs ruamel.yaml. Run scripts/install.ps1 or uv sync in a clone."
    assert not (tmp_path / "app").exists()
    pytest.importorskip("ruamel.yaml")
    cli_only = script.replace("('textual', 'ruamel')", "('textual',)")
    p = subprocess.run([sys.executable, "-c", cli_only, "--config", str(config_path), "project", "new", "app",
                        "--path", str(tmp_path), "--yes", "--doctor", "none", "--json"],
                       capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["project"] == "app"


def test_solution_found_two_levels_down_and_build_dirs_skipped(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    # Real C++ repo layout: the solution lives in Code/Build/; build outputs hold stray copies.
    monkeypatch.setattr(setup, "_msbuild", lambda: "msbuild")
    (tmp_path / "Code" / "Build").mkdir(parents=True)
    (tmp_path / "Code" / "Build" / "App.sln").write_text("", encoding="utf-8")
    (tmp_path / "node_modules" / "x").mkdir(parents=True)
    (tmp_path / "node_modules" / "x" / "Other.sln").write_text("", encoding="utf-8")
    guess = setup.detect_build(tmp_path)[0]
    assert guess.system == "msbuild" and '"Code/Build/App.sln"' in guess.build["cmd"]
    (tmp_path / "a" / "b" / "c" / "d").mkdir(parents=True)
    (tmp_path / "Code" / "Build" / "App.sln").unlink()
    (tmp_path / "a" / "b" / "c" / "d" / "Deep.sln").write_text("", encoding="utf-8")
    assert setup.detect_build(tmp_path)[0].system == "none"   # deeper than 3 levels


def test_snippet_paths_use_forward_slashes(tmp_path: Path) -> None:
    guess = setup.BuildGuess("none", None, [], "")
    snippet = setup.project_snippet("app", tmp_path / "repo", "main", guess)
    assert "\\" not in snippet["repo"] and "\\" not in snippet["worktree_root"]
    assert snippet["repo"] == (tmp_path / "repo").resolve().as_posix()


@pytest.mark.parametrize("directory", [None, "projects/demo", "planning"])
def test_planning_preview(config_path: Path, directory: str | None) -> None:
    overrides = {"planning_dir": directory} if directory else {}
    snippet = setup.project_snippet("demo", config_path.parent, "main", setup.BuildGuess("none"), **overrides)
    pending = setup.pending_planning(config_path, "demo", snippet.get("planning_dir"))
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    data["projects"]["demo"] = snippet
    config_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    project = load_config(config_path).project("demo")
    assert pending == [project.tasks_dir, project.notes_dir, project.plan_path, project.standing_rules]
    assert setup.scaffold_planning(config_path, "demo") == pending
    assert project.standing_rules is not None and project.standing_rules.is_file()
    assert setup.pending_planning(config_path, "demo") == []
