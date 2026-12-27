"""Upgrade from a wheel. The detached Windows supervisor uses only the base Python stdlib."""

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import urlopen


RELEASE = "https://api.github.com/repos/Howard2000/multi-agent-orchestrator/releases/latest"
INSTALL = ["tool", "install", "--force", "--managed-python", "--python", "3.14"]


class UpgradeError(Exception):
    """Installation cannot be replaced safely."""


def latest_wheel() -> str:
    try:
        with urlopen(RELEASE, timeout=30) as response:
            assets = json.load(response)["assets"]
        for asset in assets:
            url = asset["browser_download_url"]
            if urlsplit(url).path.lower().endswith(".whl"):
                return str(url)
    except HTTPError as exc:
        if exc.code == 404:
            raise UpgradeError(f"No GitHub release found at {RELEASE}. Use --source with a wheel.") from exc
        raise UpgradeError(f"{RELEASE}: {exc}") from exc
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise UpgradeError(f"Cannot read latest release at {RELEASE}: {exc}") from exc
    raise UpgradeError("No wheel attached to the latest GitHub release. Use --source with a wheel.")


def wheel_source(source: str) -> tuple[str, str]:
    if not source.lower().startswith(("https://", "http://", "file://")):
        path = Path(source).expanduser().resolve()
        if not path.is_file():
            raise UpgradeError(f"Wheel file not found: {path}")
        source = path.as_uri()
    name = unquote(urlsplit(source).path.rsplit("/", 1)[-1])
    match = re.fullmatch(r"orch-([^-]+)-.+\.whl", name, re.IGNORECASE)
    if not match or any(c.isspace() for c in source):
        raise UpgradeError(f"Expected an orch wheel file or URL, got {source!r}")
    return source, match[1]


def _belongs(executable: str, env: Path, launcher: Path) -> bool:
    return bool(executable) and (Path(executable) == launcher or Path(executable).is_relative_to(env))


def blockers(env: Path, launcher: Path) -> list[str]:
    import psutil

    current = psutil.Process()
    ignored = {current.pid, *(p.pid for p in current.parents())}
    rows = [p.info for p in psutil.process_iter(["pid", "ppid", "exe", "cmdline"])]
    installed = {row["pid"] for row in rows if _belongs(row["exe"], env, launcher)}
    result = []
    for row in rows:
        if row["pid"] in ignored or (row["pid"] not in installed and row["ppid"] not in installed):
            continue
        command = subprocess.list2cmdline(row["cmdline"]) if row["cmdline"] else row["exe"]
        result.append(f"PID {row['pid']} {command or '(command unavailable)'}")
    return result


def check_idle(env: Path, launcher: Path) -> None:
    busy = blockers(env, launcher)
    if busy:
        raise UpgradeError("Close these programs before upgrading orch:\n" + "\n".join(busy))


def _repair(command: list[str]) -> str:
    if sys.platform == "win32":
        return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in command)
    return shlex.join(command)


def install(command: list[str], launcher: Path) -> None:
    """A short-lived hook can lock a file even after the last process scan."""
    deadline = time.monotonic() + 30
    error = ""
    for attempt in range(1, 6):
        print(f"Installing orch (attempt {attempt})", flush=True)
        try:
            status = subprocess.run(command).returncode
            if status == 0:
                error = ""
                break
            error = f"uv exited with code {status}"
        except OSError as exc:
            error = str(exc)
        print(error, flush=True)
        if attempt == 5 or time.monotonic() + 2 >= deadline:
            break
        time.sleep(2)
    try:
        if subprocess.run([str(launcher), "--version"]).returncode:
            error = "orch --version failed"
    except OSError as exc:
        error = f"orch --version failed: {exc}"
    if error:
        raise UpgradeError(f"{error}. Close all orch programs and repair with:\n{_repair(command)}")


def _wait_and_check(pids: list[int], launcher: Path) -> None:
    import psutil

    for pid in pids:
        try:
            psutil.Process(pid).wait(timeout=30)
        except psutil.NoSuchProcess:
            continue
        except psutil.TimeoutExpired as exc:
            raise UpgradeError(f"PID {pid} still running. Upgrade cancelled.") from exc
    check_idle(Path(sys.prefix), launcher)


def _supervise(python: str, pids: str, launcher: str, *command: str) -> int:
    # Even importing psutil here would leave its .pyd locked during replacement.
    # Run the final check in a short-lived child of the original environment.
    check = [python, "-I", "-m", "orch.upgrade", "--check", pids, launcher]
    if subprocess.run(check).returncode:
        print("Upgrade cancelled before replacing any files.")
        return 1
    install(list(command), Path(launcher))
    return 0


def detach(command: list[str], env: Path, launcher: Path, log: Path) -> None:
    import psutil
    from orch.launch import background_options, spawn_breakaway

    current = psutil.Process()
    wait_for = [current.pid]
    for parent in current.parents():
        try:
            if _belongs(parent.exe(), env, launcher):
                wait_for.append(parent.pid)
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            continue
    base = Path(getattr(sys, "_base_executable", sys.executable))
    if _belongs(str(base), env, launcher):
        raise UpgradeError("Cannot find Python outside the tool environment. Run scripts/install.ps1 instead.")
    args = [str(base), "-I", "-S", "-X", "utf8", str(Path(__file__).resolve()), sys.executable,
            ",".join(map(str, wait_for)), str(launcher), *command]
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w", encoding="utf-8") as stream:
        stream.write(f"If installation fails, close orch and repair with:\n{_repair(command)}\n")
        stream.flush()
        spawn_breakaway(args, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                        cwd=log.parent, **background_options())
    print(f"Upgrade started in the background. Check {log} for the result.\n"
          f"If installation fails, close orch and repair with:\n{_repair(command)}")


def _tool_dir(uv: Path, *args: str) -> Path:
    result = subprocess.run([str(uv), "tool", "dir", *args], capture_output=True, encoding="utf-8")
    if result.returncode or not result.stdout.strip():
        raise UpgradeError(f"uv tool dir failed: {result.stderr.strip()}")
    return Path(result.stdout.strip())


def upgrade(source: str | None) -> None:
    from orch import __version__, home, programs

    env = Path(sys.prefix)
    if not (env / "uv-receipt.toml").is_file():
        raise UpgradeError("This is not a uv tool installation. In a source clone run git pull and uv sync, "
                           "or update with the installer you used.")
    uv = programs.resolve("uv")
    if uv is None:
        raise UpgradeError("uv not found on PATH. Run scripts/install.ps1 to update orch.")
    try:
        if (_tool_dir(uv) / "orch").resolve() != env.resolve():
            raise UpgradeError(f"{env} is outside the current uv tool directory. Use its original installer.")
        launcher = _tool_dir(uv, "--bin") / ("orch.exe" if os.name == "nt" else "orch")
        check_idle(env, launcher)
        wheel, version = wheel_source(source or latest_wheel())
        if version == __version__:
            print(f"orch {__version__} is already up to date.")
            return
        if (
            re.fullmatch(r"\d+(?:\.\d+)*", version) and re.fullmatch(r"\d+(?:\.\d+)*", __version__)
            and tuple(map(int, version.split("."))) < tuple(map(int, __version__.split(".")))
        ):
            print(f"The wheel version {version} is older than installed orch {__version__}. Skipping downgrade.")
            return
        command = [str(uv), *INSTALL, f"orch[tui,app] @ {wheel}"]
        if sys.platform == "win32":
            detach(command, env, launcher, home.home_dir() / "upgrade.log")
        else:
            install(command, launcher)
    except (OSError, ValueError) as exc:
        raise UpgradeError(f"Cannot upgrade orch: {exc}") from exc


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--check":
            _wait_and_check([int(pid) for pid in sys.argv[2].split(",")], Path(sys.argv[3]))
        else:
            sys.exit(_supervise(*sys.argv[1:]))
    except (OSError, UpgradeError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
