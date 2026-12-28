"""Find programs on PATH without implicit current-directory or shell lookup."""

from collections.abc import Mapping
from functools import lru_cache
import ntpath
import os
from pathlib import Path


def _explicit(name: str) -> bool:
    return "/" in name or "\\" in name or bool(ntpath.splitdrive(name)[0])


def _variable(env: Mapping[str, str], key: str, default: str = "") -> str:
    # Worker overrides can have mixed-case keys even in an ordinary dict.
    if os.name == "nt" and env is not os.environ:
        for name, value in env.items():
            if name.upper() == key:
                default = value
        return default
    return env.get(key, default)


@lru_cache(maxsize=256)
def _search(name: str, path: str, pathext: str, find_all: bool) -> tuple[Path, ...]:
    names = [name]
    if os.name == "nt":
        extensions = tuple(ext.lower() for ext in pathext.split(";") if ext and not _explicit(ext))
        if not name.lower().endswith(extensions):
            names = [name + ext for ext in extensions]
    matches: list[Path] = []
    for entry in path.split(os.pathsep):
        directory = Path(entry.strip('"') if os.name == "nt" else entry)
        if not directory.is_absolute():
            continue
        for filename in names:
            candidate = directory / filename
            try:
                if not candidate.is_file() or (os.name != "nt" and not os.access(candidate, os.X_OK)):
                    continue
            except OSError:
                continue
            if not find_all:
                return (candidate,)
            if candidate not in matches:
                matches.append(candidate)
    if not matches:
        # lru_cache skips exceptions, so a later installation is visible immediately.
        raise FileNotFoundError(name)
    return tuple(matches)


def _lookup(name: str, env: Mapping[str, str] | None, find_all: bool) -> tuple[Path, ...]:
    if _explicit(name):
        return (Path(name),)
    if not name:
        return ()
    if env is None:
        env = os.environ
    path = _variable(env, "PATH")
    pathext = _variable(env, "PATHEXT", ".COM;.EXE;.BAT;.CMD") if os.name == "nt" else ""
    try:
        return _search(name, path, pathext, find_all)
    except FileNotFoundError:
        return ()


def resolve(name: str, env: Mapping[str, str] | None = None) -> Path | None:
    """Return an explicit path unchanged or the first program on PATH."""
    matches = _lookup(name, env, False)
    return matches[0] if matches else None


def resolve_all(name: str, env: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    """List distinct matches in launch order for doctor."""
    return _lookup(name, env, True)


def require(name: str, env: Mapping[str, str] | None = None) -> str:
    """Return argv[0] for a direct launch, preserving explicit spellings like ./demo."""
    if _explicit(name):
        return name
    program = resolve(name, env)
    if program is None:
        raise FileNotFoundError(f"{name} not found on PATH")
    return str(program)
