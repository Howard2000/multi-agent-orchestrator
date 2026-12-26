"""Short-lived, machine-local records of successful verification."""

from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
from pathlib import Path
import platform
from typing import Literal
from urllib.parse import quote
from uuid import uuid4

from orch.config import CheckSpec


_TTL = timedelta(hours=24)


@dataclass(frozen=True)
class Record:
    tree: str
    task: str
    round: int
    source: Literal["task", "integration", "baseline"]
    ts: str


def key(tree: str, checks: list[CheckSpec], prepare_digest: str) -> str:
    # A merge verifies only the always checks, even when the task ran extra checks.
    required = [asdict(check) for check in checks if check.run == "always"]
    payload = [2, tree, required, prepare_digest, platform.node()]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _path(data_dir: Path, project: str, tree: str, checks: list[CheckSpec], prepare_digest: str) -> Path:
    return data_dir / "verified" / quote(project, safe="") / f"{key(tree, checks, prepare_digest)}.json"


def invalidate(data_dir: Path, project: str, tree: str, checks: list[CheckSpec], prepare_digest: str) -> None:
    """Discard even a concurrent success for content that failed verification."""
    _path(data_dir, project, tree, checks, prepare_digest).unlink(missing_ok=True)


def _read(path: Path) -> Record | None:
    try:
        record = Record(**json.loads(path.read_text(encoding="utf-8-sig")))
        if (not isinstance(record.tree, str) or not record.tree
                or not isinstance(record.task, str) or not record.task.strip()
                or type(record.round) is not int or record.round < 0
                or record.source not in ("task", "integration", "baseline")
                or datetime.fromisoformat(record.ts).tzinfo is None):
            return None
        return record
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def find(data_dir: Path, project: str, tree: str, checks: list[CheckSpec],
         prepare_digest: str) -> Record | None:
    record = _read(_path(data_dir, project, tree, checks, prepare_digest))
    if record and record.tree == tree:
        age = datetime.now(UTC) - datetime.fromisoformat(record.ts)
        if timedelta(0) <= age < _TTL:
            return record
    return None


def write(data_dir: Path, project: str, tree: str, checks: list[CheckSpec], prepare_digest: str,
          *, task: str, round: int, source: Literal["task", "integration", "baseline"]) -> None:
    try:
        path = _path(data_dir, project, tree, checks, prepare_digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(UTC)
        record = Record(tree, task, round, source, now.isoformat())
        temporary = path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(asdict(record)), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        for other in path.parent.glob("*.json"):
            if other != path:
                prior = _read(other)
                if prior and now - datetime.fromisoformat(prior.ts) >= _TTL:
                    other.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError) as exc:
        logging.warning("Could not save verification record for %s/%s: %s", project, task, exc)
