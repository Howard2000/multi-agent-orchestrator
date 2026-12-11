"""Run ruff lint checks, falling back to stdin piping under transparent encryption."""

from pathlib import Path
import shutil
import subprocess
import sys


def _ruff_command() -> list[str]:
    if executable := shutil.which("ruff"):
        return [executable]
    return [sys.executable, "-m", "ruff"]


def main(argv: list[str] | None = None) -> int:
    targets = argv if argv is not None else sys.argv[1:]
    if not targets:
        targets = ["src", "tests"]
    base = _ruff_command()
    direct = subprocess.run([*base, "check", *targets], capture_output=True)
    stdout = direct.stdout.decode("utf-8", errors="replace")
    stderr = direct.stderr.decode("utf-8", errors="replace")
    if direct.returncode == 0:
        if stdout:
            print(stdout, end="")
        return 0
    if "E902" not in stdout and "E902" not in stderr:
        if stdout:
            print(stdout, end="")
        if stderr:
            print(stderr, end="", file=sys.stderr)
        return direct.returncode

    # Transparent encryption on Windows can prevent standalone Rust binaries from
    # reading decrypted source bytes directly from disk; stream via Python instead.
    files: list[Path] = []
    for raw_target in targets:
        target = Path(raw_target)
        if target.is_file():
            files.append(target)
        elif target.is_dir():
            files.extend(sorted(target.rglob("*.py")))
    failed = 0
    for path in files:
        result = subprocess.run(
            [*base, "check", "--stdin-filename", str(path), "-"],
            input=path.read_bytes(),
            capture_output=True,
        )
        if result.returncode != 0:
            failed += 1
            out = result.stdout.decode("utf-8", errors="replace").strip()
            err = result.stderr.decode("utf-8", errors="replace").strip()
            if out:
                print(out)
            if err:
                print(err, file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
