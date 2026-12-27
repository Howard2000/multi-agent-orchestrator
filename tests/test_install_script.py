import os
from pathlib import Path
import subprocess
import sys

import pytest


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell installer")
SCRIPT = Path(__file__).resolve().parents[1] / "scripts/install.ps1"
WHEEL = "https://example.invalid/orch-1.0.0-py3-none-any.whl"


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir()
    folder = tmp_path / "bin"
    folder.mkdir()
    appdata = tmp_path / "appdata"
    appdata.mkdir()
    return dict(os.environ, USERPROFILE=str(home), HOME=str(home), ORCH_HOME=str(home / ".orch"),
                APPDATA=str(appdata), LOCALAPPDATA=str(appdata), PATH=str(folder), PATHEXT=".EXE;.CMD;.BAT",
                ORCH_INSTALL_SOURCE=WHEEL, SCRIPT=str(SCRIPT), CALLS=str(tmp_path / "calls.txt"))


def powershell(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    exe = Path(env["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return subprocess.run([str(exe), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", *args],
                          cwd=env["HOME"], env=env, capture_output=True, text=True, errors="replace", timeout=30)


def fake_uv(env: dict[str, str], *, fail_early: bool = False) -> None:
    fail = "exit /b 17" if fail_early else (
        'if "%2"=="dir" (\n  echo %USERPROFILE%\n  exit /b 0\n)\nexit /b 17'
    )
    (Path(env["PATH"]) / "uv.cmd").write_text(
        '@echo off\necho %* >> "%CALLS%"\n' + fail + "\n", encoding="utf-8")


@pytest.mark.parametrize("uv", [True, False])
def test_dry_run(env: dict[str, str], uv: bool) -> None:
    assert SCRIPT.read_bytes().isascii()
    if uv:
        fake_uv(env)
    else:
        env["ORCH_INSTALL_SOURCE"] = ""
    # Windows PowerShell can create AppData when it initializes a fresh profile.
    # Compare the entire tree in the same session, immediately around the installer.
    result = powershell(env, "-Command", (
        "function Get-HomeTree { "
        "  (Get-ChildItem -LiteralPath $env:HOME -Force -Recurse -Name -ErrorAction Stop) -join '|' "
        "}; "
        "$null=Get-Command -Name uv -CommandType Application -ErrorAction SilentlyContinue; "
        "$tree=Get-HomeTree; "
        "$before=$env:Path; & $env:SCRIPT -DryRun; "
        "if ($env:Path -cne $before) {throw 'PATH changed'}; "
        "if ((Get-HomeTree) -cne $tree) {throw 'Home directory changed'}"
    ))
    assert result.returncode == 0, result.stderr
    assert ("astral.sh/uv/install.ps1" in result.stdout) is not uv
    assert (WHEEL if uv else "releases/latest") in result.stdout
    for step in ("uv tool install --force", "--managed-python", "orch[tui,app] @ ", "uv tool update-shell",
                 "PATH", "orch setup", "Git", "worker", "planner"):
        assert step in result.stdout
    assert not Path(env["CALLS"]).exists()


def test_file_stops_at_first_failure(env: dict[str, str]) -> None:
    fake_uv(env, fail_early=True)
    result = powershell(env, "-File", str(SCRIPT), "-Source", WHEEL)
    assert result.returncode != 0
    assert "uv tool dir failed" in result.stderr
    assert Path(env["CALLS"]).read_text(encoding="utf-8").strip() == "tool dir"
    assert "update-shell" not in result.stdout


def test_iex_throws_without_exiting_and_uses_direct_reference(env: dict[str, str]) -> None:
    fake_uv(env)
    result = powershell(env, "-Command", (
        "function Get-CimInstance { return @() }; "
        "try { Get-Content -Raw -LiteralPath $env:SCRIPT | iex } catch { Write-Output $_.Exception.Message }; "
        "Write-Output 'still here'"
    ))
    assert result.returncode == 0, result.stderr
    assert "still here" in result.stdout and "uv tool install failed" in result.stdout
    calls = Path(env["CALLS"]).read_text(encoding="utf-8").splitlines()
    assert len(calls) == 3
    assert calls[-1].startswith("tool install --force")
    assert f"orch[tui,app] @ {WHEEL}" in calls[-1]
    assert "orch" not in calls[-1].split()


def test_explicit_source_and_no_setup(env: dict[str, str]) -> None:
    result = powershell(env, "-File", str(SCRIPT), "-DryRun", "-NoSetup", "-Source", "demo.whl")
    assert result.returncode == 0, result.stderr
    assert "demo.whl" in result.stdout and WHEEL not in result.stdout
    assert "orch setup" not in result.stdout
