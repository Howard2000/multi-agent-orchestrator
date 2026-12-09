"""Export a clean public snapshot of this repository into a new git repository.

The private history may mention real projects and uses work identities, so the public
repository starts from a single commit made with the identity you pass here.

Usage:
  uv run python scripts/export_public.py OUT_DIR --denylist PRIVATE_TERMS.txt \
      --name "Your Name" --email "id+user@users.noreply.github.com" [--tag v0.1.0] [--ref HEAD]

Steps: refuse a dirty working tree or a non-empty OUT_DIR; extract the tracked files of
REF (`git archive`, so ignored files such as .codex-runs/ and CLAUDE.local.md never leave);
`git init`; scan the export with scripts/check_public.py; commit once as NAME <EMAIL>;
tag; print what to push. Nothing is pushed.
"""

import argparse
import io
from pathlib import Path
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]


def git(args: list[str], cwd: Path, *, env_identity: tuple[str, str] | None = None) -> str:
    command = ["git.exe" if sys.platform == "win32" else "git"]
    if env_identity:
        name, email = env_identity
        command += ["-c", f"user.name={name}", "-c", f"user.email={email}"]
    result = subprocess.run(command + args, cwd=cwd, capture_output=True, encoding="utf-8")
    if result.returncode:
        raise SystemExit(f"git {' '.join(args)} failed in {cwd}:\n{result.stderr.strip()}")
    return result.stdout


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", type=Path)
    parser.add_argument("--denylist", type=Path, required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--email", required=True)
    parser.add_argument("--tag", default="v0.1.0")
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--message", default=None)
    args = parser.parse_args()

    if git(["status", "--porcelain"], ROOT).strip():
        raise SystemExit("working tree is not clean; commit or stash first")
    out = args.out.resolve()
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} is not empty")
    if not args.denylist.is_file():
        raise SystemExit(f"{args.denylist}: denylist not found")
    if "@" not in args.email:
        raise SystemExit("--email must be an email address")

    out.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(["git.exe" if sys.platform == "win32" else "git", "archive", "--format=tar",
                              args.ref], cwd=ROOT, capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(out, filter="data")
    print(f"extracted {args.ref} into {out}")

    git(["init", "-q", "-b", "main"], out)
    # -f: the export holds exactly the tracked files of REF; .gitignore patterns must not
    # drop any of them (an `orch.yaml` pattern once dropped examples/toy/orch.yaml).
    git(["add", "-A", "-f"], out)
    scan = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_public.py"),
                           "--denylist", str(args.denylist.resolve()), "--root", str(out)])
    if scan.returncode:
        raise SystemExit(f"denylist scan found hits in the export ({out}); nothing was committed")

    version = args.tag.lstrip("v")
    message = args.message or f"orch {version}: first public release"
    git(["commit", "-q", "-m", message], out, env_identity=(args.name, args.email))
    git(["tag", "-a", args.tag, "-m", f"orch {version}"], out, env_identity=(args.name, args.email))
    files = len(git(["ls-files"], out).splitlines())
    author = git(["log", "-1", "--format=%an <%ae>"], out).strip()
    print(f"committed {files} files as {author}, tagged {args.tag}")
    print("next (not done by this script):")
    print(f"  git -C {out} remote add origin <public repository URL>")
    print(f"  git -C {out} push -u origin main --tags")
    return 0


if __name__ == "__main__":
    sys.exit(main())
