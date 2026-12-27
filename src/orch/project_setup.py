"""Detect project settings and prepare local repositories and planning files."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field, fields, MISSING
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time
from typing import Any

import yaml

from orch import programs
from orch.config import BuildSpec, ConfigError, Project, TestSpec, load_config, planning_tasks_dir
from orch.config_doc import ConfigDoc, ConfigFile
from orch.home import is_home_config
from orch.worktree import git, verify_base_branch, verify_branch_name


@dataclass
class RepoInfo:
    root: Path
    is_git: bool
    branches: list[str]
    current: str | None
    default_branch: str | None
    dirty: bool


@dataclass
class BuildGuess:
    system: str
    build: dict[str, Any] | None = None
    tests: list[dict[str, Any]] = field(default_factory=list)
    note: str = ""


def inspect_repo(path: Path) -> RepoInfo:
    path = Path(path).expanduser().resolve()
    root = git(["rev-parse", "--show-toplevel"], path, check=False).strip() if path.is_dir() else ""
    if not root:
        return RepoInfo(path, False, [], None, None, False)
    path = Path(root).resolve()
    branches = git(["for-each-ref", "--sort=refname", "--format=%(refname:strip=2)", "refs/heads"], path).splitlines()
    head = git(["symbolic-ref", "--quiet", "HEAD"], path, check=False).strip()
    current = head.removeprefix("refs/heads/") or None
    default = current or next((b for b in ("main", "master", *branches) if b in branches), None)
    return RepoInfo(path, True, branches, current, default, bool(git(["status", "--porcelain"], path)))


def _msbuild() -> str:
    installer = Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft Visual Studio/Installer/vswhere.exe"
    executable = installer if installer.is_absolute() and installer.is_file() else programs.resolve("vswhere.exe")
    if executable:
        try:
            result = subprocess.run([str(executable), "-latest", "-requires", "Microsoft.Component.MSBuild",
                                     "-find", r"MSBuild\**\Bin\MSBuild.exe", "-utf8"],
                                    capture_output=True, encoding="utf-8-sig", timeout=10)
            if result.returncode == 0 and result.stdout.strip():
                return '"' + result.stdout.strip().splitlines()[0] + '"'
        except (OSError, UnicodeError, subprocess.TimeoutExpired):
            pass
    return "msbuild"


_SKIP_DIRS = {".git", ".orch-tmp", ".orch-wt", ".vs", ".venv", "node_modules", "build", "out",
              "bin", "obj", "x64", "Debug", "Release", "packages"}


def _find_solution(root: Path, max_depth: int = 3) -> Path | None:
    """The shallowest `*.sln` up to `max_depth` levels down (real C++ repos often keep it in
    e.g. `Code/Build/`), skipping VCS, dependency and build-output directories."""
    level = [root]
    for _ in range(max_depth + 1):
        found = sorted((p for d in level for p in d.glob("*.sln") if p.is_file()),
                       key=lambda p: p.relative_to(root).as_posix().casefold())
        if found:
            return found[0]
        level = [child for d in level for child in sorted(d.iterdir())
                 if child.is_dir() and not child.is_symlink() and child.name not in _SKIP_DIRS]
    return None


def detect_build(root: Path) -> list[BuildGuess]:
    root = Path(root)
    guesses: list[BuildGuess] = []

    def add(system: str, build: str | None, test: str | None, *, parser: str = "none", note: str = "") -> None:
        build_spec = dict(cmd=build, cwd=".", timeout_min=20, error_parser=parser) if build else None
        tests = [dict(name=system, cmd=test, cwd=".", timeout_sec=120)] if test else []
        guesses.append(BuildGuess(system, build_spec, tests, note))

    solution = _find_solution(root)
    if solution:
        cmd = f'{_msbuild()} "{solution.relative_to(root).as_posix()}" /p:Configuration=Debug /p:Platform=x64 /m /v:minimal /nologo'
        add("msbuild", cmd, None, parser="msbuild", note="add a smoke test")
    if (root / "CMakeLists.txt").is_file():
        shell = "cmd /c" if os.name == "nt" else "sh -c"
        add("cmake", f'{shell} "cmake -S . -B build && cmake --build build"',
            "ctest --test-dir build --output-on-failure")
    if (root / "pyproject.toml").is_file():
        add("python", None, "uv run pytest -q" if (root / "uv.lock").is_file() else "python -m pytest -q")
    package = root / "package.json"
    if package.is_file():
        try:
            metadata = json.loads(package.read_text(encoding="utf-8-sig"))
        except (ValueError, UnicodeError):
            metadata = {}
        scripts = metadata.get("scripts") if isinstance(metadata, dict) else None
        manager = next((cmd for marker, cmd in [("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn")]
                        if (root / marker).is_file()), "npm")
        add("node", "npm run build" if isinstance(scripts, dict) and "build" in scripts else None, manager + " test")
    if (root / "Cargo.toml").is_file():
        add("cargo", "cargo build", "cargo test")
    if (root / "go.mod").is_file():
        add("go", "go build ./...", "go test ./...")
    return guesses or [BuildGuess("none")]


def default_worktree_root(repo: Path) -> Path:
    return Path(repo).resolve().parent / ".orch-wt"


def validate_name(name: str, existing: Collection[str] = ()) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise ConfigError(f"Invalid project name {name!r}: use letters, digits, dots, underscores or hyphens")
    if name in existing:
        raise ConfigError(f"Project {name!r} is already configured")


def _omit_defaults(values: dict[str, Any], schema: type) -> dict[str, Any]:
    result = values.copy()
    for f in fields(schema):
        if f.name in result:
            default = f.default_factory() if f.default_factory is not MISSING else f.default
            if result[f.name] == default:
                del result[f.name]
    return result


def project_snippet(name: str, repo: Path, base: str, guess: BuildGuess, *,
                    config_path: Path | None = None, **overrides: Any) -> dict[str, Any]:
    validate_name(name)
    # Forward slashes: they match hand-written configs (D:/repo) and never need YAML escaping.
    values: dict[str, Any] = dict(repo=repo.resolve().as_posix(), base_branch=base,
                                 worktree_root=default_worktree_root(repo).as_posix(),
                                 build=guess.build, tests=guess.tests)
    if config_path is not None and is_home_config(config_path):
        values["planning_dir"] = f"projects/{name}"
    values.update(overrides)
    if "planning_dir" in values:
        values["planning_dir"] = Path(values["planning_dir"]).as_posix()
    planning = Path(values.get("planning_dir", "."))
    values.setdefault("standing_rules", (planning / "rules" / f"{name}.md").as_posix())
    values["worktree_root"] = Path(values["worktree_root"]).as_posix()
    if isinstance(values["build"], dict):
        values["build"] = _omit_defaults(values["build"], BuildSpec)
    values["tests"] = [_omit_defaults(t, TestSpec) for t in values["tests"] or []]
    return _omit_defaults(values, Project)


def _planning_paths(config_path: Path, name: str,
                    planning_dir: str | Path | None = None) -> tuple[Path, Path, Path, Path]:
    validate_name(name)
    root = config_path.resolve().parent
    if planning_dir is not None:
        root = root / Path(planning_dir).expanduser()
    elif config_path.is_file():
        project = load_config(config_path).projects.get(name)
        if project:
            root = project.planning_dir
    return (planning_tasks_dir(root, name), root / "progress" / name,
            root / "plans" / f"{name}.yaml", root / "rules" / f"{name}.md")


def pending_planning(config_path: Path, name: str, planning_dir: str | Path | None = None) -> list[Path]:
    tasks, progress, plan, rules = _planning_paths(config_path, name, planning_dir)
    missing = []
    for path in (tasks, progress, plan, rules):
        if path.parent.exists() and not path.parent.is_dir():
            raise ConfigError(f"{path.parent}: expected planning directory")
        if not path.exists():
            missing.append(path)
        elif path.is_dir() != (path in (tasks, progress)):
            raise ConfigError(f"{path}: unexpected planning path type")
    return missing


def scaffold_planning(config_path: Path, name: str) -> list[Path]:
    tasks, progress, plan, rules = _planning_paths(config_path, name)
    created = []
    for path in (tasks, progress):
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.mkdir()
        except FileExistsError as exc:
            if not path.is_dir():
                raise ConfigError(f"{path}: expected planning directory") from exc
        else:
            created.append(path)
    contents = ((plan, yaml.safe_dump(dict(project=name, milestones=[], tasks=[]), sort_keys=False)),
                (rules, f"# {name} standing rules\n\n- Coding conventions: [describe project conventions].\n"
                        "- Files never to touch: [list protected paths].\n- Run tests with: [test command].\n"))
    for path, content in contents:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("x", encoding="utf-8") as out:
                out.write(content)
        except FileExistsError as exc:
            if not path.is_file():
                raise ConfigError(f"{path}: expected planning file") from exc
        else:
            created.append(path)
    return created


def new_repo_target(parent: Path, name: str, branch: str) -> Path:
    validate_name(name)
    parent = parent.expanduser().resolve()
    if not parent.is_dir():
        raise ConfigError(f"{parent}: parent directory does not exist")
    verify_branch_name(parent, branch, "initial branch")
    target = parent / name
    if target.is_symlink() or (target.exists() and (not target.is_dir() or any(target.iterdir()))):
        raise ConfigError(f"{target}: repository target must be an empty directory")
    return target


def create_empty_repo(parent: Path, name: str, branch: str = "main") -> Path:
    target = new_repo_target(parent, name, branch)
    # Stage the first commit before publishing anything into the requested directory.
    with TemporaryDirectory(dir=target.parent, prefix=".orch-init-") as tmp:
        staging = Path(tmp) / name
        staging.mkdir()
        git(["init", "-b", branch], staging)
        for key in ("user.name", "user.email"):
            if not git(["config", "--get", key], staging, check=False).strip():
                raise ConfigError(f"{target}: configure Git user.name and user.email before creating a project")
        (staging / "README.md").write_text(f"# {name}\n", encoding="utf-8")
        (staging / ".gitignore").write_text(".orch-tmp/\nbuild/\n.venv/\nnode_modules/\n", encoding="utf-8")
        git(["add", "--", "README.md", ".gitignore"], staging)
        git(["commit", "-m", "Initial commit"], staging)
        if target.exists():
            target.rmdir()  # Only succeeds while the pre-existing directory is still empty.
        # Windows can briefly hold files in the staged repository open after the commit.
        deadline = time.monotonic() + 5
        while True:
            try:
                staging.rename(target)
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    return target


def preview_project(doc: ConfigFile, name: str, snippet: dict[str, Any]) -> str:
    if isinstance(doc, ConfigDoc):
        existing = doc.get(("projects",), {})
        validate_name(name, existing if isinstance(existing, dict) else {})
        doc.set(("projects", name), snippet)
        text = doc.render()
    else:
        # The starter file has no projects key. Append a whole section without
        # rewriting any user settings on a core-only install.
        validate_name(name)
        try:
            data = yaml.safe_load(doc.source)
        except yaml.YAMLError as exc:
            raise ConfigError(f"{doc.path}: {exc}") from exc
        if not isinstance(data, dict) or "projects" in data:
            raise ConfigError("orch project needs ruamel.yaml. Run scripts/install.ps1 or uv sync in a clone.")
        section = yaml.safe_dump({"projects": {name: snippet}}, sort_keys=False)
        text = doc.original + doc.newline + section.replace("\n", doc.newline)
    errors = doc.validate(text)
    if errors:
        raise ConfigError("\n".join(errors))
    return text


def save_project(doc: ConfigFile, text: str, name: str, repo: Path, base: str, *,
                 initial_branch: str | None, scaffold: bool = True) -> list[Path]:
    if doc.changed_on_disk():
        raise ConfigError(f"{doc.path}: changed on disk — reload")
    if initial_branch is not None:
        if base != initial_branch:
            raise ConfigError(f"base_branch must match initial branch {initial_branch!r}")
        create_empty_repo(repo.parent, repo.name, initial_branch)
    verify_base_branch(repo, base)
    backup_dir = load_config(doc.path).server.data_dir / "backups"
    try:
        doc.save(text, backup_dir=backup_dir)
    except (OSError, ConfigError) as exc:
        if initial_branch is not None:
            raise ConfigError(f"{exc}. Repository created at {repo}; retry with this existing repository.") from exc
        raise
    try:
        return scaffold_planning(doc.path, name) if scaffold else []
    except (OSError, ConfigError) as exc:
        raise ConfigError(f"{doc.path}: saved project {name!r}, planning scaffold incomplete: {exc}") from exc
