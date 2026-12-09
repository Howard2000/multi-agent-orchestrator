"""Create (or reset) the toy target repository used for the M1 end-to-end check.

Usage: uv run python examples/toy/setup_toy.py [ROOT]   (default ROOT = ~/orch-toy)

Pass ROOT to choose a different destination.

Layout created:
  ROOT/repo   git repo (branch main) with calc.py, build.py, check.py
  ROOT/wt     worktree root (created by orch)
  ROOT/data   orch data dir
"""

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

CALC = '''# stamp: {stamp}
"""Tiny calculator module."""


def add(a: int, b: int) -> int:
    return a + b


def sub(a: int, b: int) -> int:
    return a - b
'''

# The "compiler": syntax check + a stamp rule the agent cannot guess up front.
# Errors are printed in MSBuild format so the msbuild parser feeds them back.
BUILD = r'''import ast, hashlib, pathlib, py_compile, sys

ok = True
for path in sorted(pathlib.Path(".").glob("*.py")):
    try:
        py_compile.compile(str(path), doraise=True)
    except py_compile.PyCompileError as exc:
        line = getattr(exc.exc_value, "lineno", 1) or 1
        print(f"{path.resolve()}({line},1): error PY0001: {exc.exc_value.msg}")
        ok = False

calc = pathlib.Path("calc.py")
src = calc.read_text(encoding="utf-8")
names = sorted(n.name for n in ast.parse(src).body if isinstance(n, ast.FunctionDef))
stamp = hashlib.sha256(",".join(names).encode()).hexdigest()[:8]
first = src.splitlines()[0] if src else ""
if first != f"# stamp: {stamp}":
    print(f"{calc.resolve()}(1,1): error TOY001: build stamp mismatch: first line must be exactly '# stamp: {stamp}' "
          f"(sha256 of sorted function names {names}, first 8 hex chars), found '{first}'")
    ok = False
print("Build succeeded." if ok else "Build FAILED.")
sys.exit(0 if ok else 1)
'''

CHECK = '''import calc

assert calc.add(2, 3) == 5
assert calc.sub(5, 3) == 2
if hasattr(calc, "mul"):
    assert calc.mul(4, 3) == 12, "mul(4, 3) should be 12"
print("checks passed")
'''


def stamp_for(names: list[str]) -> str:
    import hashlib
    return hashlib.sha256(",".join(sorted(names)).encode()).hexdigest()[:8]


def git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "~/orch-toy").expanduser()
    repo = root / "repo"
    if root.exists():
        if (repo / ".git").exists():
            subprocess.run(["git", "worktree", "prune"], cwd=repo, capture_output=True)
        def make_writable(func, path, _exc):  # git objects are read-only on Windows
            os.chmod(path, stat.S_IWRITE)
            func(path)

        shutil.rmtree(root, onexc=make_writable)
    repo.mkdir(parents=True)
    (repo / "calc.py").write_text(CALC.format(stamp=stamp_for(["add", "sub"])), encoding="utf-8")
    (repo / "build.py").write_text(BUILD, encoding="utf-8")
    (repo / "check.py").write_text(CHECK, encoding="utf-8")
    git("-c", "init.defaultBranch=main", "init", cwd=repo)
    git("config", "user.name", "orch-toy", cwd=repo)
    git("config", "user.email", "orch-toy@example.invalid", cwd=repo)
    git("add", ".", cwd=repo)
    git("commit", "-m", "toy baseline", cwd=repo)
    (root / "wt").mkdir()
    (root / "data").mkdir()
    print(f"toy repo ready at {repo}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
