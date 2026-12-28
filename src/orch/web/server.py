"""Loopback-only HTTP API, static board, and periodic scheduling."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import math
import os
from pathlib import Path, PureWindowsPath
import secrets
import socket
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
import webbrowser

from orch import __version__, autopilot, home, integration, ops, scheduler
from orch.config import Config, ConfigError, load_config
from orch.launch import launch_driver
from orch.locks import FileLock
from orch.ops import Launch
from orch.plan.model import PlanError
from orch.proc import process_created
from orch.server_state import ServerError, ServerState, read_state, remove_state, write_state
from orch.store import StoreError, TaskRecord, TaskStore
from orch.tray import run_tray
from orch.taskspec import TaskSpecError
from orch.web import api, sse
from orch.worktree import WorktreeError


CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".json": "application/json"}
MISSING_ASSETS = b"<!doctype html><html><head><title>orch</title></head><body><p>The board assets are missing. The JSON API is available.</p></body></html>"


@dataclass
class _TickStats:
    tick_count: int = 0
    last_tick: str | None = None
    last_tick_duration_s: float | None = None
    last_tick_error: str | None = None
    launched_total: int = 0


def _url(host: str, port: int) -> str:
    return f"http://{'[::1]' if host == '::1' else host}:{port}/"


def _write_route(path: str) -> tuple[str, str | None]:
    match path.split("/"):
        case ["", "api", "v1", "tasks"]:
            return "submit", None
        case ["", "api", "v1", "schedule"]:
            return "schedule", None
        case ["", "api", "v1", "tasks", task_id, action] if task_id:
            if action in {"abort", "reopen"}:
                return action, task_id
            if action and action not in {"events", "diff"}:
                raise api.APIError(404, "Unknown API route")
    raise api.APIError(405, "Only GET and HEAD are supported")


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.stop = threading.Event()
        self.ticker: threading.Thread | None = None
        self.restarter: threading.Thread | None = None
        self.restart_scan = threading.Event()
        super().__init__(*args, **kwargs)

    def shutdown(self) -> None:
        self.stop.set()
        super().shutdown()

    def server_close(self) -> None:
        self.stop.set()
        super().server_close()
        if self.ticker is not None:
            self.ticker.join()
        if self.restarter is not None:
            self.restart_scan.set()
            # Version checks and filesystem calls may not return immediately on cancellation.
            self.restarter.join(timeout=2)


def make_server(config: Config, *, host: str, port: int, static_dir: Path | None = None,
                schedule_interval: float = 5.0, launch: Launch | None = None,
                state_dir: Path | None = None, started: str | None = None,
                token: str | None = None) -> _Server:
    """Bind the HTTP socket and run ticks against the caller's chosen data directory."""
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise ConfigError(f"server.host: {host!r} is not a loopback address")
    if not math.isfinite(schedule_interval) or schedule_interval < 0:
        raise ConfigError("schedule_interval must be finite and nonnegative")
    if not 0 <= port <= 65535:
        raise ConfigError("server.port must be between 0 and 65535")
    started = started or datetime.now(timezone.utc).isoformat()
    start_clock = time.monotonic()
    ticks = _TickStats()
    tick_lock = threading.Lock()

    def tick_snapshot() -> dict[str, Any]:
        with tick_lock:
            return {**asdict(ticks), "schedule_interval": schedule_interval}

    if state_dir is not None and state_dir != config.server.data_dir:
        config = replace(config, server=replace(config.server, data_dir=state_dir))
    store = TaskStore(config.server.data_dir)
    assets = static_dir if static_dir is not None else files("orch").joinpath("assets", "web")
    def default_launch(record: TaskRecord) -> int:
        return launch_driver(config, record)

    active_launch: Launch = launch if launch is not None else default_launch

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            assert isinstance(self.server, ThreadingHTTPServer)
            bound_port = self.server.server_port
            allowed = {f"127.0.0.1:{bound_port}", f"localhost:{bound_port}", f"[::1]:{bound_port}"}
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or hosts[0] not in allowed:
                self.respond(403, {"error": "Forbidden Host header"})
                return False
            if self.command not in {"GET", "HEAD", "POST"}:
                self.respond(405, {"error": "Only GET and HEAD are supported"}, allow=True)
                return False
            return True

        def respond(self, status: int, body: Any, content_type: str = "application/json", *, allow: bool = False) -> None:
            if isinstance(body, bytes):
                data = body
            elif content_type == "application/json":
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            else:
                data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            if content_type.startswith("text/html"):
                self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'")
            if allow:
                self.send_header("Allow", "GET, HEAD")
            if status == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def do_HEAD(self) -> None:
            self.do_GET()

        def write_body(self, fields: dict[str, type]) -> dict[str, Any]:
            origins = self.headers.get_all("Origin", [])
            if origins and origins != [_url(host, server.server_port).rstrip("/")]:
                raise api.APIError(403, "Forbidden Origin header")
            if (len(self.headers.get_all("Content-Type", [])) != 1
                    or self.headers.get_content_type() != "application/json"):
                raise api.APIError(415, "Expected Content-Type application/json")
            lengths = self.headers.get_all("Content-Length", [])
            if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                    or not lengths[0].isascii() or not lengths[0].isdigit()):
                raise api.APIError(400, "Expected a single Content-Length")
            digits = lengths[0].lstrip("0") or "0"
            if len(digits) > 5 or int(digits) > 64 * 1024:
                raise api.APIError(413, "JSON body exceeds 64 KiB")
            length = int(digits)
            data = self.rfile.read(length)
            if len(data) != length:
                raise api.APIError(400, "Incomplete JSON body")
            try:
                body = json.loads(data.decode("utf-8-sig"))
            except (ValueError, RecursionError) as exc:
                raise api.APIError(400, "Invalid JSON body") from exc
            if not isinstance(body, dict):
                raise api.APIError(400, "Expected a JSON object")
            for name, value in body.items():
                if name not in fields:
                    raise api.APIError(400, f"Unknown field: {name!r}")
                if not isinstance(value, fields[name]):
                    raise api.APIError(400, f"Invalid type for field {name!r}")
                if isinstance(value, str):
                    try:
                        value.encode("utf-8")
                    except UnicodeEncodeError as exc:
                        raise api.APIError(400, f"Invalid Unicode in field {name!r}") from exc
            return body

        def do_POST(self) -> None:
            try:
                action, task_id = _write_route(unquote(urlsplit(self.path).path))
                credentials = self.headers.get_all("Authorization", [])
                if (not token or len(credentials) != 1 or not hmac.compare_digest(
                        credentials[0].encode(), f"Bearer {token}".encode())):
                    raise api.APIError(401, "Valid bearer token required")
                # Attribution only: authenticated clients may say they are the TUI. Any
                # other value (including "cli" or the reserved "auto") stays "api".
                by = "tui" if self.headers.get_all("X-Orch-By", []) == ["tui"] else "api"
                result: Any
                if action == "submit":
                    body = self.write_body({"spec": str, "profile": str, "base_branch": str, "ignore_deps": bool})
                    if not body.get("spec") or "\x00" in body["spec"]:
                        raise api.APIError(400, "Expected a task spec path")
                    current = load_config(config.path) if home.is_home_config(config.path) else config
                    if current.server.data_dir.resolve() != config.server.data_dir.resolve():
                        raise ConfigError("server.data_dir changed. Restart the server before submitting tasks.")
                    result = ops.submit(current, store, Path(body.pop("spec")), launch=active_launch, by=by, **body)
                elif action == "schedule":
                    self.write_body({})
                    result = ops.schedule_now(config, store, launch=active_launch)
                elif action == "abort":
                    self.write_body({})
                    assert task_id is not None
                    result = ops.abort(config, store, task_id, by=by)
                else:
                    body = self.write_body({"reason": str, "profile": str})
                    assert task_id is not None
                    result = ops.reopen(config, store, task_id, launch=active_launch, by=by, **body)
                self.respond(201 if action == "submit" else 200, asdict(result))
            except (api.APIError, ops.OpsError) as exc:
                self.respond(exc.status, {"error": str(exc)}, allow=exc.status == 405)
                # Finish the response before closing a socket with an unread request
                # body. On Windows an immediate close can reset the connection.
                try:
                    self.connection.shutdown(socket.SHUT_WR)
                    self.connection.settimeout(0.2)
                    deadline = time.monotonic() + 0.2
                    while time.monotonic() < deadline and self.rfile.read1(8192):
                        pass
                except OSError:
                    pass
            except (TaskSpecError, ConfigError) as exc:
                self.respond(400, {"error": str(exc)})
            except StoreError as exc:
                conflict = exc.__cause__ is None or isinstance(exc.__cause__, FileExistsError)
                self.respond(409 if conflict else 500, {"error": str(exc)})
            except (scheduler.SchedulerError, OSError) as exc:
                self.respond(500, {"error": str(exc)})

        def do_GET(self) -> None:
            try:
                self.dispatch()
            except api.APIError as exc:
                self.respond(exc.status, {"error": str(exc)})
            except PlanError as exc:
                self.respond(422, {"error": str(exc)})
            except (StoreError, WorktreeError, ConfigError, autopilot.AutopilotError, integration.IntegrationError,
                    OSError) as exc:
                if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
                    return
                self.respond(500, {"error": str(exc)})

        def dispatch(self) -> None:
            url = urlsplit(self.path)
            path = unquote(url.path)
            if path == "/api/v1/server":
                self.respond(200, {"pid": os.getpid(), "version": __version__, "started": started,
                                   "uptime_s": time.monotonic() - start_clock,
                                   "url": _url(host, server.server_port),
                                   "quota": api.quota_status(config), **tick_snapshot()})
                return
            if path.startswith("/api/v1/"):
                path = "/api/" + path.removeprefix("/api/v1/")
            query = parse_qs(url.query, keep_blank_values=True)
            parts = path.strip("/").split("/")
            if path == "/api/config":
                self.respond(200, api.get_config(config))
            elif path == "/api/autopilot":
                self.respond(200, api.autopilot_runs(config, milestones=query.get("milestones") == ["1"]))
            elif len(parts) == 5 and parts[:2] == ["api", "autopilot"] and parts[4] == "acceptance":
                self.respond(200, api.milestone_acceptance(config, store, parts[2], parts[3]))
            elif path == "/api/tasks":
                self.respond(200, api.list_tasks(config, store))
            elif path == "/api/agents":
                self.respond(200, api.list_agents(config, store))
            elif path == "/api/slots":
                self.respond(200, api.slots(config, store))
            elif path == "/api/stream":
                stream = sse.EventStream(store.tasks_dir, query.get("since", [None])[0])
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD":
                    self.connection.settimeout(5)
                    sse.write_stream(self, stream, server.stop, ticks=tick_snapshot)
            elif len(parts) >= 3 and parts[:2] == ["api", "tasks"]:
                task_id = parts[2]
                api.task_record(store, task_id)
                if len(parts) == 3:
                    self.respond(200, api.task_detail(store, task_id))
                elif parts[3:] == ["events"]:
                    try:
                        after = int(query.get("after", ["0"])[0])
                    except ValueError as exc:
                        raise api.APIError(400, "after must be a nonnegative integer") from exc
                    types = set(query["types"][0].split(",")) if "types" in query else None
                    self.respond(200, api.task_events(store, task_id, after=after, types=types))
                elif parts[3:] == ["sessions"]:
                    self.respond(200, api.task_sessions(store, task_id, config))
                elif parts[3:] == ["diff"]:
                    self.respond(200, api.task_diff(config, store, task_id, stat=query.get("stat") == ["1"]), "text/plain; charset=utf-8")
                elif len(parts) == 6 and parts[3] == "files":
                    self.respond(200, api.task_file(store, task_id, parts[4], parts[5]), "text/plain; charset=utf-8")
                else:
                    raise api.APIError(404, "Unknown API route")
            elif len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] in {"progress", "gantt"}:
                self.respond(200, api.project_progress(config, parts[2], as_gantt=parts[3] == "gantt"))
            else:
                self.static(path)

        def static(self, path: str) -> None:
            name = "index.html" if path == "/" else path.removeprefix("/static/")
            if path != "/" and not path.startswith("/static/"):
                raise api.APIError(404, "Not found")
            if ("\\" in name or "\x00" in name or PureWindowsPath(name).drive or
                    name.startswith("/") or any(part in {".", "..", ""} for part in name.split("/"))):
                raise api.APIError(404, "Invalid static path")
            if path == "/" and not assets.is_dir():
                self.respond(200, MISSING_ASSETS, CONTENT_TYPES[".html"])
                return
            target = assets.joinpath(*name.split("/"))
            if isinstance(target, Path) and isinstance(assets, Path) and not target.resolve().is_relative_to(assets.resolve()):
                raise api.APIError(404, "Invalid static path")
            content_type = CONTENT_TYPES.get(Path(name).suffix.lower())
            if content_type is None or not target.is_file():
                raise api.APIError(404, "Not found")
            self.respond(200, target.read_bytes(), content_type)

    class IPv6Server(_Server):
        address_family = socket.AF_INET6

    server = (IPv6Server if host == "::1" else _Server)((host, port), Handler)
    if schedule_interval > 0:
        def restart_runs() -> None:
            while not server.stop.is_set():
                server.restart_scan.wait()
                if server.stop.is_set():
                    return
                try:
                    autopilot.restart_dead_runs(config, abort=server.stop)
                except Exception as exc:
                    print(f"orch serve autopilot: {exc}", file=sys.stderr, flush=True)
                finally:
                    server.restart_scan.clear()

        server.restarter = threading.Thread(target=restart_runs, name="orch-autopilot-restart", daemon=True)
        server.restarter.start()

        def tick() -> None:
            while not server.stop.wait(schedule_interval):
                server.restart_scan.set()
                before = time.monotonic()
                error = None
                launched = 0
                try:
                    launched = len(scheduler.schedule(config, store, launch=active_launch))
                except Exception as exc:
                    error = str(exc)
                    print(f"orch serve scheduler: {exc}", file=sys.stderr, flush=True)
                with tick_lock:
                    ticks.tick_count += 1
                    ticks.last_tick = datetime.now(timezone.utc).isoformat()
                    ticks.last_tick_duration_s = time.monotonic() - before
                    ticks.last_tick_error = error
                    ticks.launched_total += launched

        server.ticker = threading.Thread(target=tick, name="orch-scheduler", daemon=True)
        server.ticker.start()
    return server


class _StopRequested(Exception):
    """Leave serve_forever from its own service_actions callback."""


@contextmanager
def _instance_lock(data_dir: Path) -> Iterator[ServerState | None]:
    """Yield the existing owner, or hold its lock until the new server closes."""
    lock_path = data_dir / "server.lock"
    # A simultaneous starter may already own the lock but still be binding.
    deadline = time.monotonic() + 15
    while True:
        if state := read_state(data_dir):
            yield state
            return
        with FileLock(lock_path, timeout=0.1) as lock:
            if lock.acquired:
                yield None
                return
        if time.monotonic() >= deadline:
            raise ServerError(f"{lock_path}: timed out waiting for server startup")


def run_server(config: Config, *, host: str, port: int, open_browser: bool = False,
               schedule_interval: float = 5.0, launch: Launch | None = None,
               tray: bool = False) -> int:
    data_dir = config.server.data_dir
    with _instance_lock(data_dir) as existing:
        if existing:
            print(f"orch server already running: {existing.url} (pid {existing.pid})")
            return 0
        stop_file = data_dir / "server.stop"
        stop_file.unlink(missing_ok=True)
        next_poll = time.monotonic()

        def poll_stop() -> None:
            nonlocal next_poll
            if time.monotonic() >= next_poll:
                next_poll = time.monotonic() + 1
                if stop_file.exists():
                    raise _StopRequested

        pid = os.getpid()
        created = process_created(pid)
        if created is None:
            raise ServerError(f"{data_dir / 'server.json'}: cannot identify process {pid}")
        started = datetime.now(timezone.utc).isoformat()
        token = secrets.token_urlsafe(32)
        server = make_server(config, host=host, port=port, schedule_interval=schedule_interval,
                             launch=launch, started=started, token=token)
        tray_thread: threading.Thread | None = None
        try:
            state = ServerState(pid, created, host, server.server_port, _url(host, server.server_port),
                                token, started, __version__,
                                str(config.path.resolve()), schedule_interval, headless=not tray)
            server.service_actions = poll_stop  # type: ignore[method-assign]
            write_state(data_dir, state)
            if tray:
                thread = threading.Thread(target=run_tray, name="orch-tray", args=(config,),
                                          kwargs={"stop": server.stop, "url": state.url,
                                                  "request_stop": stop_file.touch})
                thread.start()
                tray_thread = thread
            print(state.url, flush=True)
            if open_browser:
                webbrowser.open(state.url)
            server.serve_forever()
        except (KeyboardInterrupt, _StopRequested):
            pass
        finally:
            if tray_thread is not None:
                server.stop.set()
            try:
                server.server_close()
            finally:
                if tray_thread is not None:
                    tray_thread.join()
                stop_file.unlink(missing_ok=True)
                remove_state(data_dir)
    return 0


def serve(config: Config, *, host: str, port: int, open_browser: bool = False,
          schedule_interval: float = 5.0, launch: Launch | None = None) -> None:
    run_server(config, host=host, port=port, open_browser=open_browser,
               schedule_interval=schedule_interval, launch=launch)
