"""Task data and operations for a viewer sharing the server's data directory."""

from dataclasses import asdict
from collections.abc import Iterator
from functools import partial
from http.client import HTTPConnection
import json
from pathlib import Path
import re
from select import select
from time import monotonic
from threading import Event
from typing import Any
from urllib.parse import quote, urlencode

from orch import autopilot, launch, ops
from orch.config import Config
from orch.pipeline import _acceptance_checks
from orch.server_state import ServerState, read_state
from orch.store import TaskStore
from orch.taskspec import TaskSpecError, parse_task
from orch.web import api


Row = dict[str, Any]
EVENT_TYPES = {"state", "review", "check", "audit", "error"}
FRAME_END = re.compile(rb"\r?\n\r?\n")


def _frames(pending: bytearray) -> Iterator[tuple[str, Row, str | None]]:
    """Remove complete SSE frames, leaving any partial UTF-8 or frame for the next read."""
    while match := FRAME_END.search(pending):
        frame = pending[:match.start()].decode("utf-8")
        del pending[:match.end()]
        fields: dict[str, str] = {}
        lines: list[str] = []
        for line in frame.split("\n"):
            key, _, value = line.rstrip("\r").partition(":")
            if key == "data":
                lines.append(value.removeprefix(" "))
            else:
                fields[key] = value.removeprefix(" ")
        if "event" in fields and lines:
            yield fields["event"], json.loads("\n".join(lines)), fields.get("id")


class LocalBackend:
    def __init__(self, config: Config, store: TaskStore | None = None) -> None:
        self.config = config
        self.store = store or TaskStore(config.server.data_dir)

    def projects(self) -> list[str]:
        return sorted(self.config.projects)

    def submittable(self, project: str) -> list[Path]:
        paths = []
        for path in sorted(self.config.project(project).tasks_dir.glob("*.md")):
            try:
                spec = parse_task(path)
            except TaskSpecError as exc:
                if isinstance(exc.__cause__, OSError):
                    raise
                continue
            if spec.project == project and not self.store.exists(spec.id):
                paths.append(path)
        return paths

    def list_tasks(self) -> list[Row]:
        return api.list_tasks(self.config, self.store)

    def _detail(self, task_id: str) -> Row:
        return api.task_detail(self.store, task_id)

    def task_detail(self, task_id: str, *, include_events: bool = True) -> Row:
        detail = self._detail(task_id)
        if include_events:
            detail["events"] = self.task_events(task_id, types=EVENT_TYPES)["events"]
            detail["sessions"] = self.task_sessions(task_id)
        spec = self.store.load(task_id).spec()
        detail["depends_on"] = spec.depends_on
        detail["requested_checks"] = list(_acceptance_checks(spec))
        return detail

    def task_events(self, task_id: str, after: int = 0, types: set[str] | None = None) -> Row:
        return api.task_events(self.store, task_id, after=after, types=types)

    def task_file(self, task_id: str, category: str, name: str) -> str:
        return api.task_file(self.store, task_id, category, name)

    def task_diff(self, task_id: str, stat: bool = False) -> str | None:
        try:
            return self._diff(task_id, stat)
        except api.APIError as exc:
            if exc.status == 404:
                return None
            raise

    def _diff(self, task_id: str, stat: bool) -> str:
        return api.task_diff(self.config, self.store, task_id, stat=stat)

    def project_gantt(self, project: str) -> Row:
        return api.project_progress(self.config, project, as_gantt=True)

    def autopilot_runs(self) -> list[Row]:
        return api.autopilot_runs(self.config, milestones=True)

    def acceptance(self, project: str, milestone: str) -> Row:
        return api.milestone_acceptance(self.config, self.store, project, milestone)

    def stop_autopilot(self, project: str, milestone: str) -> str:
        return f"Stop requested for {autopilot.stop(self.config, project, milestone=milestone)}"

    def list_agents(self) -> list[Row]:
        return api.list_agents(self.config, self.store)

    def slots(self) -> Row:
        return api.slots(self.config, self.store)

    def task_sessions(self, task_id: str) -> list[Row]:
        return api.task_sessions(self.store, task_id, self.config)

    def server(self) -> Row | None:
        return None

    def submit(self, spec: Path, *, profile: str | None = None, ignore_deps: bool = False) -> Row:
        return asdict(ops.submit(self.config, self.store, spec, profile=profile, ignore_deps=ignore_deps,
                                 launch=partial(launch.launch_driver, self.config), by="tui"))

    def reopen(self, task_id: str, *, reason: str = "", profile: str | None = None) -> Row:
        return asdict(ops.reopen(self.config, self.store, task_id, reason=reason, profile=profile,
                                 launch=partial(launch.launch_driver, self.config), by="tui"))

    def abort(self, task_id: str) -> Row:
        return asdict(ops.abort(self.config, self.store, task_id, by="tui"))

    def approval_preview(self, task_id: str) -> ops.ApprovalPreview:
        return ops.approval_preview(self.config, self.store, task_id)

    def approve(self, task_id: str, *, merge: bool = False, permits: list[str] | None = None) -> ops.Approved:
        return ops.approve(self.config, self.store, task_id, merge=merge, permits=permits, by="tui")


class ServerBackend(LocalBackend):
    def __init__(self, config: Config, state: ServerState, store: TaskStore | None = None) -> None:
        super().__init__(config, store)
        self.state = state
        self.last_token: str | None = None
        self._stopped = Event()

    def _request(self, path: str, body: Row | None = None) -> Any:
        connection = HTTPConnection(self.state.host, self.state.port, timeout=4)
        headers = {"User-Agent": "orch-tui"}
        payload = None
        if body is not None:
            headers.update({"Authorization": f"Bearer {self.state.token}", "Content-Type": "application/json",
                            "X-Orch-By": "tui"})
            payload = json.dumps({key: value for key, value in body.items() if value is not None})
        try:
            connection.request("GET" if body is None else "POST", "/api/v1/" + path, payload, headers)
            response = connection.getresponse()
            raw = response.read()
            result = json.loads(raw) if response.headers.get_content_type() == "application/json" else raw.decode("utf-8")
            if response.status >= 400:
                msg = result.get("error", response.reason) if isinstance(result, dict) else str(result)
                raise api.APIError(response.status, msg)
            return result
        finally:
            connection.close()

    def list_tasks(self) -> list[Row]:
        return self._request("tasks")

    def _detail(self, task_id: str) -> Row:
        return self._request("tasks/" + quote(task_id, safe=""))

    def task_events(self, task_id: str, after: int = 0, types: set[str] | None = None) -> Row:
        query = {"after": str(after)}
        if types is not None:
            query["types"] = ",".join(sorted(types))
        return self._request(f"tasks/{quote(task_id, safe='')}/events?{urlencode(query)}")

    def task_file(self, task_id: str, category: str, name: str) -> str:
        return self._request("tasks/{}/files/{}/{}".format(*(quote(s, safe="") for s in (task_id, category, name))))

    def _diff(self, task_id: str, stat: bool) -> str:
        return self._request(f"tasks/{quote(task_id, safe='')}/diff?stat={int(stat)}")

    def project_gantt(self, project: str) -> Row:
        return self._request(f"projects/{quote(project, safe='')}/gantt")

    def stop_stream(self) -> None:
        self._stopped.set()

    def stream(self, since: str | None = None) -> Iterator[tuple[str, Row]]:
        """Read one connection. last_token is the cursor of the last yielded frame."""
        connection = HTTPConnection(self.state.host, self.state.port, timeout=4)
        if since is None:
            since = self.last_token
        try:
            path = "/api/v1/stream" + ("?" + urlencode({"since": since}) if since is not None else "")
            connection.request("GET", path, headers={"Accept": "text/event-stream"})
            sock = connection.sock
            assert sock is not None
            if self._stopped.is_set():
                return
            with connection.getresponse() as response:
                if response.status != 200:
                    raise api.APIError(response.status, response.reason)
                # Headers may already have buffered the first frame. read1
                # drains that buffer in one read. Thereafter wait on the
                # socket between chunks so cancellation also wakes an idle
                # Windows reader without waiting for the 15-second heartbeat.
                chunk = response.read1(65536)
                pending = bytearray()
                while chunk and not self._stopped.is_set():
                    pending.extend(chunk)
                    for kind, payload, token in _frames(pending):
                        if token is not None:
                            self.last_token = token
                        yield kind, payload
                    deadline = monotonic() + 20
                    while not self._stopped.is_set():
                        if select([sock], [], [], 0.25)[0]:
                            break
                        if monotonic() >= deadline:
                            raise TimeoutError("Event stream heartbeat timed out")
                    if self._stopped.is_set():
                        return
                    chunk = response.read1(65536)
        finally:
            connection.close()

    def autopilot_runs(self) -> list[Row]:
        return self._request("autopilot?milestones=1")

    def acceptance(self, project: str, milestone: str) -> Row:
        return self._request(f"autopilot/{quote(project, safe='')}/{quote(milestone, safe='')}/acceptance")

    def list_agents(self) -> list[Row]:
        return self._request("agents")

    def slots(self) -> Row:
        return self._request("slots")

    def task_sessions(self, task_id: str) -> list[Row]:
        return self._request(f"tasks/{quote(task_id, safe='')}/sessions")

    def server(self) -> Row:
        return self._request("server")

    def submit(self, spec: Path, *, profile: str | None = None, ignore_deps: bool = False) -> Row:
        return self._request("tasks", {"spec": str(spec.resolve()), "profile": profile, "ignore_deps": ignore_deps})

    def reopen(self, task_id: str, *, reason: str = "", profile: str | None = None) -> Row:
        return self._request(f"tasks/{quote(task_id, safe='')}/reopen", {"reason": reason, "profile": profile})

    def abort(self, task_id: str) -> Row:
        return self._request(f"tasks/{quote(task_id, safe='')}/abort", {})


def choose_backend(config: Config, store: TaskStore | None = None) -> LocalBackend:
    state = read_state(config.server.data_dir)
    return ServerBackend(config, state, store) if state else LocalBackend(config, store)
