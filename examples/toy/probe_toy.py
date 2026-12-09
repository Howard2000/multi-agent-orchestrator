"""Sanity-check the toy project with the runner alone (no Codex): baseline passes, adding mul breaks the build."""

import subprocess
from pathlib import Path

from orch.config import load_config
from orch.runner import format_issues, run_build, run_tests

cfg = load_config(Path(__file__).with_name("orch.yaml"))
project = cfg.project("toy")
repo = project.repo
out = repo.parent / "probe"
out.mkdir(exist_ok=True)

build = run_build(project.build, repo, out / "b0.log")
tests = run_tests(project.tests, repo, out, 0)
print("baseline build ok:", build.ok, "| tests ok:", [t.ok for t in tests])

calc = repo / "calc.py"
calc.write_text(calc.read_text(encoding="utf-8") + "\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8")
try:
    build = run_build(project.build, repo, out / "b1.log")
    print("after adding mul, build ok:", build.ok)
    print(format_issues(build.errors))
finally:
    subprocess.run(["git", "checkout", "--", "calc.py"], cwd=repo, check=True)
