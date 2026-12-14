"""Filesystem-backed task specifications, metadata, and event logs."""

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
from typing import Any

import yaml

from orch.events import EventLog, now_iso
from orch.locks import LockError, file_write_lock, read_text_with_retry
from orch.states import State, check_transition
from orch.taskspec import TaskSpec, parse_task


class StoreError(Exception):
    """An unreadable or unwritable task store entry."""


def _replace_with_retry(src: Path, dst: Path, attempts: int = 20, delay_s: float = 0.05) -> None:
    """os.replace, retrying transient Windows sharing violations.

    On Windows the replace fails with PermissionError while any process (reader thread,
    antivirus, the transparent-encryption filter) briefly holds the target open.
    """
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay_s)


@dataclass
class TaskRecord:
    id: str
    dir: Path
    meta: dict
    events: EventLog

    @property
    def state(self) -> State:
        return State(self.meta["state"])

    @property
    def round(self) -> int:
        return self.meta["round"]

    def _write_locked(self, data: dict[str, Any], path: Path) -> None:
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.dir,
                                    prefix=".meta.", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(payload)
                stream.flush()
            _replace_with_retry(temporary, path)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _save(self) -> None:
        path = self.dir / "meta.json"
        try:
            with file_write_lock(self.dir / ".meta.lock"):
                self._write_locked(self.meta, path)
        except (LockError, OSError, TypeError, ValueError) as exc:
            raise StoreError(f"{path}: {exc}") from exc

    def transition(self, dst: State, **fields: Any) -> None:
        src = self.state
        check_transition(src, dst)
        self.update(state=dst.value)
        self.events.append("state", round=self.round, **{**fields, "from": src.value, "to": dst.value})

    def update(self, **fields: Any) -> None:
        path = self.dir / "meta.json"
        try:
            with file_write_lock(self.dir / ".meta.lock"):
                if path.exists():
                    latest = json.loads(read_text_with_retry(path))
                    if not isinstance(latest, dict):
                        raise ValueError("meta.json must be a JSON object")
                else:
                    latest = dict(self.meta)
                latest.update(fields)
                latest["updated"] = now_iso()
                self._write_locked(latest, path)
                self.meta.clear()
                self.meta.update(latest)
        except (LockError, OSError, UnicodeError, TypeError, ValueError) as exc:
            raise StoreError(f"{path}: {exc}") from exc

    def round_path(self, n: int, suffix: str) -> Path:
        rounds = self.dir / "rounds"
        try:
            rounds.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StoreError(f"{rounds}: {exc}") from exc
        return rounds / f"r{n}.{suffix}"

    def spec(self) -> TaskSpec:
        return parse_task(self.dir / "task.md")


class TaskStore:
    def __init__(self, data_dir: Path) -> None:
        self.tasks_dir = data_dir / "tasks"

    def create(self, spec: TaskSpec, profile: str) -> TaskRecord:
        directory = self.tasks_dir / spec.id
        try:
            directory.mkdir(parents=True)
        except FileExistsError as exc:
            raise StoreError(f"{directory}: task id {spec.id!r} already exists") from exc
        except OSError as exc:
            raise StoreError(f"{directory}: {exc}") from exc
        try:
            if spec.source is not None:
                text = spec.source.read_text(encoding="utf-8")
            else:
                frontmatter = {key: getattr(spec, key) for key in (
                    "id", "project", "title", "tags", "profile", "files_hint", "acceptance",
                    "milestone", "depends_on"
                )}
                if spec.base_branch is not None:
                    frontmatter["base_branch"] = spec.base_branch
                text = "---\n" + yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False) + "---\n" + spec.body
            (directory / "task.md").write_text(text, encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise StoreError(f"{directory / 'task.md'} (source {spec.source}): {exc}") from exc
        timestamp = now_iso()
        meta = {
            "id": spec.id, "project": spec.project, "title": spec.title,
            "tags": spec.tags, "profile": profile, "state": State.DRAFT.value,
            "round": 0, "created": timestamp, "updated": timestamp,
            "session": None, "branch": None, "worktree": None,
        }
        record = TaskRecord(spec.id, directory, meta, EventLog(directory / "events.jsonl", spec.id))
        record._save()
        record.events.append("state", None, **{"from": None, "to": State.DRAFT.value})
        return record

    def load(self, task_id: str) -> TaskRecord:
        directory = self.tasks_dir / task_id
        path = directory / "meta.json"
        try:
            meta = json.loads(read_text_with_retry(path))
        except (OSError, UnicodeError, ValueError) as exc:
            raise StoreError(f"{path}: {exc}") from exc
        return TaskRecord(task_id, directory, meta, EventLog(directory / "events.jsonl", task_id))

    def exists(self, task_id: str) -> bool:
        return (self.tasks_dir / task_id / "meta.json").is_file()

    def list(self) -> list[TaskRecord]:
        if not self.tasks_dir.exists():
            return []
        records = [self.load(path.name) for path in sorted(self.tasks_dir.iterdir()) if path.is_dir()]
        return sorted(records, key=lambda record: datetime.fromisoformat(record.meta["created"]))
