from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_public.py"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git.exe", "init", str(root)], check=True, capture_output=True)
    return root


def run_scan(repo: Path, denylist: str, *, default_root: bool = False) -> subprocess.CompletedProcess[str]:
    terms = repo.parent / "private-terms.txt"
    terms.write_text(denylist, encoding="utf-8")
    subprocess.run(["git.exe", "add", "."], cwd=repo, check=True, capture_output=True)
    args = [sys.executable, str(SCRIPT), "--denylist", str(terms)]
    if not default_root:
        args.extend(["--root", str(repo)])
    return subprocess.run(args, cwd=repo, capture_output=True, text=True, encoding="utf-8")


def test_literal_regex_and_comments(repo: Path) -> None:
    (repo / "sample.txt").write_bytes(b"# ignored\nPRIVATE.Name\nbuild-42\nprivateXname\n\xff\n")
    result = run_scan(repo, "\ufeff# ignored\n\nprivate.name\nre:BUILD-\\d+\n")
    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        "sample.txt:2: private.name", "sample.txt:3: re:BUILD-\\d+",
    ]
    assert str(repo.parent / "private-terms.txt") not in result.stdout + result.stderr


def test_path_hit(repo: Path) -> None:
    (repo / "Private Name.txt").write_text("clean", encoding="utf-8")
    result = run_scan(repo, "private name")
    assert result.returncode == 1
    assert result.stdout.strip() == "Private Name.txt: (path) private name"


def test_skips(repo: Path) -> None:
    (repo / "binary.dat").write_bytes(b"\0secret")
    (repo / "large.txt").write_bytes(b"secret" + b"x" * (2 * 1024 * 1024))
    result = run_scan(repo, "secret")
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "binary.dat: skipped (binary)", "large.txt: skipped (over 2 MB)",
    ]


def test_clean_default_root(repo: Path) -> None:
    (repo / "clean.txt").write_text("public example", encoding="utf-8")
    result = run_scan(repo, "secret", default_root=True)
    assert result.returncode == 0
    assert result.stdout == ""


def test_untracked_files_ignored(repo: Path) -> None:
    (repo / ".gitignore").write_text("private.txt\n", encoding="utf-8")
    (repo / "private.txt").write_text("secret", encoding="utf-8")
    result = run_scan(repo, "secret")
    assert result.returncode == 0
    assert result.stdout == ""
