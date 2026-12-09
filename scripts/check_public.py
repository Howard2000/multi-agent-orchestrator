"""Scan tracked paths and text for an externally maintained release denylist."""

import argparse
from pathlib import Path
import re
import subprocess


def read_terms(path: Path) -> list[tuple[str, re.Pattern[str]]]:
    terms = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        term = line.strip()
        if not term or term.startswith("#"):
            continue
        pattern = term[3:] if term.startswith("re:") else re.escape(term)
        terms.append((term, re.compile(pattern, re.IGNORECASE)))
    return terms


def scan(root: Path, terms: list[tuple[str, re.Pattern[str]]]) -> int:
    result = subprocess.run(
        ["git.exe", "ls-files", "-z"], cwd=root, check=True, capture_output=True,
    )
    hits = False
    for entry in result.stdout.split(b"\0"):
        if not entry:
            continue
        name = entry.decode("utf-8", errors="replace")
        for term, pattern in terms:
            if pattern.search(name):
                print(f"{name}: (path) {term}")
                hits = True
        path = root / name
        if path.stat().st_size > 2 * 1024 * 1024:
            print(f"{name}: skipped (over 2 MB)")
            continue
        content = path.read_bytes()
        if b"\0" in content[:8192]:
            print(f"{name}: skipped (binary)")
            continue
        for number, line in enumerate(content.decode("utf-8", errors="replace").splitlines(), 1):
            for term, pattern in terms:
                if pattern.search(line):
                    print(f"{name}:{number}: {term}")
                    hits = True
    return int(hits)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--denylist", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    try:
        terms = read_terms(args.denylist)
    except (OSError, UnicodeError, re.error):
        parser.exit(2, "Cannot read denylist or compile its patterns.\n")
    try:
        return scan(args.root, terms)
    except (OSError, subprocess.CalledProcessError) as exc:
        parser.exit(2, f"Cannot scan tracked files: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
