"""Configuration discovery and repository identity for short commands."""

import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from orch import programs
from orch.config import Config, ConfigError, load_config
from orch.worktree import WorktreeError, git


class NoConfigFound(ConfigError):
    """No implicit configuration exists. Explicit paths must never trigger setup."""


def home_dir() -> Path:
    return Path(os.environ.get("ORCH_HOME") or "~/.orch").expanduser().resolve()


def home_config_path() -> Path:
    return home_dir() / "orch.yaml"


def is_home_config(path: Path) -> bool:
    return path.resolve() == home_config_path()


def default_data_dir(path: Path) -> str:
    return "." if is_home_config(path) else "~/.orch"


def _common_dir(directory: Path) -> Path | None:
    try:
        common = git(["rev-parse", "--path-format=absolute", "--git-common-dir"], directory)
        return Path(common.rstrip("\r\n")).resolve()
    except (WorktreeError, OSError):
        return None


def _matches(config: Config, common: Path) -> list[str]:
    return [name for name, project in config.projects.items() if _common_dir(project.repo) == common]


def matching_projects(config: Config) -> list[str]:
    common = _common_dir(Path.cwd())
    return _matches(config, common) if common is not None else []


def _registered_checkout(config: Config) -> bool:
    cwd = Path.cwd()
    common = _common_dir(cwd)
    if common is not None:
        return bool(_matches(config, common))
    # A missing Git executable must not let a local file take over a known checkout.
    # Only use containment to reject an override, never to infer a project.
    return any(cwd.is_relative_to(project.repo.resolve()) for project in config.projects.values())


def default_config_path(source_file: Path) -> Path:
    """Search implicit locations, keeping a registered checkout from overriding its config."""
    local = Path("orch.yaml")
    source = source_file.resolve().parent.parent
    repository = source.parent / local if source.name == "src" else None
    home = home_config_path()
    if local.is_file():
        if local.absolute() in (repository, home) or not home.is_file():
            return local
        if not _registered_checkout(load_config(home)):
            return local
        print(f"Ignoring {local.absolute()} in a repository registered in {home}", file=sys.stderr)
    if repository is not None and repository.is_file():
        return repository
    if home.is_file():
        return home
    locations = [local.absolute(), repository, home]
    raise NoConfigFound(
        "No config found at " + ", ".join(str(p) for p in locations if p is not None)
        + ". Run orch init in a project, or use --config or ORCH_CONFIG."
    )


def create_home_config() -> Path:
    """Publish a complete starter file once, even if two processes start together."""
    path = home_config_path()
    if path.is_file():
        return path
    codex = programs.resolve("codex")
    agy = programs.resolve("agy") if codex is None else None
    worker = "antigravity" if agy else "codex"
    command = "executable: agy" if agy else "wrapper: codex"
    text = (
        "# Add a repository with orch project add demo --repo .\n"
        "version: 1\n"
        "workers:\n"
        f"  {worker}:\n"
        f"    type: {worker}\n"
        f"    {command}\n"
        "# Omit model and effort to use the worker's defaults.\n"
        "profiles:\n"
        "  default:\n"
        f"    worker: {worker}\n"
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stream = NamedTemporaryFile(dir=path.parent, delete=False)
        temp = Path(stream.name)
        try:
            with stream:
                stream.write(text.encode("utf-8"))
            # Windows rename and POSIX link both fail if another writer won.
            if os.name == "nt":
                temp.rename(path)
            else:
                os.link(temp, path)
        except FileExistsError:
            if not path.is_file():
                raise
            return path
        finally:
            temp.unlink(missing_ok=True)
    except OSError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    if not codex and not agy:
        print("No worker found. Install Codex or Antigravity before running tasks.", file=sys.stderr)
    return path
