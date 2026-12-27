"""Loopback HTTP integration, stream resumption, and scheduling."""

from contextlib import contextmanager
import http.client
from io import BytesIO
import json
from pathlib import Path
import threading
import time
from typing import Any, Iterator
from unittest.mock import Mock

import pytest

from orch import cli
from orch.config import Config, ConfigError, Limits, Project, Routing, ServerConfig
from orch.states import State
from orch.store import TaskStore
from orch.taskspec import TaskSpec
from orch.web import sse
from orch.web.server import make_server, serve


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(tmp_path / "orch.yaml", ServerConfig(data_dir=tmp_path / "data"),
                  {}, {}, [], Routing([], "default"), Limits(), {})


@contextmanager
def running(config: Config, **kwargs: Any) -> Iterator[Any]:
    server = make_server(config, host="127.0.0.1", port=0, schedule_interval=0, **kwargs)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        assert not thread.is_alive()


def request(server: Any, path: str, method: str = "GET", headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def test_http_guards_and_missing_assets(config: Config, tmp_path: Path) -> None:
    with running(config, static_dir=tmp_path / "missing") as server:
        status, headers, body = request(server, "/api/tasks")
        assert status == 200 and json.loads(body) == []
        assert headers["Content-Type"] == "application/json"
        assert headers["Cache-Control"] == "no-store"
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert not any(key.lower().startswith("access-control") for key in headers)
        assert request(server, "/api/tasks", headers={"Host": "evil.test"})[0] == 403
        assert request(server, "/api/tasks", headers={"Host": "localhost:1"})[0] == 403
        assert request(server, "/api/tasks", headers={"Host": f"localhost:{server.server_port}"})[0] == 200
        for method in ["POST", "PUT", "DELETE", "OPTIONS", "PATCH", "TRACE", "CUSTOM"]:
            assert request(server, "/api/tasks", method)[0] == 405
        assert request(server, "/static/../secret.html")[0] == 404
        status, headers, body = request(server, "/")
        assert status == 200 and b"board assets are missing" in body
        assert headers["Content-Security-Policy"] == "default-src 'self'; style-src 'self' 'unsafe-inline'"
        status, head_headers, body = request(server, "/", "HEAD")
        assert status == 200 and not body
        assert head_headers["Content-Length"] == headers["Content-Length"]


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.1", "example.com", "::", "127.0.0.2"])
def test_bind_guard(config: Config, host: str) -> None:
    with pytest.raises(ConfigError, match="loopback"):
        make_server(config, host=host, port=0, schedule_interval=0)


def test_static_types_and_traversal(config: Config, tmp_path: Path) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    for suffix in ["html", "js", "css", "svg", "json", "txt"]:
        (assets / f"index.{suffix}").write_text("asset", encoding="utf-8")
    with running(config, static_dir=assets) as server:
        for suffix, mime in [("html", "text/html"), ("js", "text/javascript"), ("css", "text/css"),
                             ("svg", "image/svg+xml"), ("json", "application/json")]:
            status, headers, body = request(server, f"/static/index.{suffix}")
            assert status == 200 and body == b"asset"
            assert headers["Content-Type"].startswith(mime)
        assert request(server, "/")[2] == b"asset"
        for path in ["/static/../index.html", "/static/%2e%2e/index.html", "/static/%5cindex.html",
                     "/static//index.html", "/static/C:/index.html", "/static/index.txt"]:
            assert request(server, path)[0] == 404


def test_task_routes_and_errors(config: Config) -> None:
    store = TaskStore(config.server.data_dir)
    record = store.create(TaskSpec("T-001", "demo", "Example", [], None, [], [], "", None), "default")
    record.round_path(1, "md").write_text("hello", encoding="utf-8")
    with running(config) as server:
        assert json.loads(request(server, "/api/config")[2])["data_dir"] == str(config.server.data_dir)
        assert json.loads(request(server, "/api/tasks/T-001")[2])["meta"]["id"] == record.id
        assert request(server, "/api/tasks/T-001/files/rounds/r1.md")[2] == b"hello"
        assert request(server, "/api/tasks/T-001/events?after=0&types=state")[0] == 200
        for path, status in [("/api/tasks/missing", 404), ("/api/tasks/..", 400),
                             ("/api/tasks/T-001/events?after=x", 400), ("/api/tasks/T-001/events?after=-1", 400),
                             ("/api/tasks/T-001/diff", 404), ("/api/projects/unknown/progress", 404),
                             ("/api/stream?since=invalid", 400)]:
            actual, headers, body = request(server, path)
            assert actual == status
            assert "error" in json.loads(body)
            assert headers["Cache-Control"] == "no-store"
        assert request(server, "/api/agents")[2] == b"[]"


def test_project_routes(config: Config, tmp_path: Path) -> None:
    project = Project("demo", tmp_path / "repo", "main", tmp_path / "wt", planning_dir=tmp_path)
    config.projects["demo"] = project
    project.plan_path.parent.mkdir()
    project.plan_path.write_text("project: demo\nmilestones: []\ntasks: []\n", encoding="utf-8")
    with running(config) as server:
        for route, key in [("progress", "tasks"), ("gantt", "rows")]:
            status, _, body = request(server, f"/api/projects/demo/{route}")
            assert status == 200 and json.loads(body)[key] == []
        project.plan_path.write_text("project: wrong\n", encoding="utf-8")
        status, _, body = request(server, "/api/projects/demo/progress")
        assert status == 422 and "error" in json.loads(body)


def read_message(response: http.client.HTTPResponse) -> dict[str, str]:
    message = {}
    while True:
        line = response.readline().decode("utf-8").rstrip("\r\n")
        if not line:
            return message
        key, _, value = line.partition(": ")
        message[key] = value


def connect_stream(server: Any, since: str | None = None) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse, dict[str, str]]:
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
    connection.request("GET", "/api/stream" + (f"?since={since}" if since is not None else ""))
    response = connection.getresponse()
    assert response.status == 200
    assert response.getheader("Content-Type") == "text/event-stream"
    ready = read_message(response)
    assert ready["event"] == "ready"
    assert json.loads(ready["data"])["token"] == ready["id"]
    return connection, response, ready


def test_sse_append_partial_resume_and_new_task(config: Config) -> None:
    store = TaskStore(config.server.data_dir)
    spec = TaskSpec("T-001", "demo", "Example", [], None, [], [], "", None)
    record = store.create(spec, "default")
    with running(config) as server:
        connection, response, ready = connect_stream(server)
        try:
            assert sse.decode_token(ready["id"]) == {record.id: 1}
            started = time.monotonic()
            record.events.append("audit", violations=[])
            event = read_message(response)
            assert time.monotonic() - started < 3
            assert event["event"] == "task-event"
            assert json.loads(event["data"])["line"] == 2
            token = event["id"]
        finally:
            response.close()
            connection.close()
        connection, response, ready = connect_stream(server, token)
        try:
            # Valid JSON without a newline must not be emitted yet.
            with record.events.path.open("ab") as output:
                output.write(b'{"type":"review","verdict":"pass"}')
            messages: list[dict[str, str]] = []
            reader = threading.Thread(target=lambda: messages.append(read_message(response)), daemon=True)
            reader.start()
            time.sleep(0.75)
            assert not messages
            with record.events.path.open("ab") as output:
                output.write(b"\n")
            reader.join(timeout=2)
            assert not reader.is_alive()
            assert json.loads(messages[0]["data"])["line"] == 3
            assert json.loads(messages[0]["data"])["event"]["type"] == "review"
            spec.id = "T-002"
            new = store.create(spec, "default")
            message = read_message(response)
            assert json.loads(message["data"])["task"] == new.id
            assert json.loads(message["data"])["line"] == 1
        finally:
            response.close()
            connection.close()


def test_stream_initial_partial_and_malformed(config: Config) -> None:
    store = TaskStore(config.server.data_dir)
    record = store.create(TaskSpec("T-001", "demo", "Example", [], None, [], [], "", None), "default")
    with record.events.path.open("ab") as output:
        output.write(b'bad\n{"type":"audit"}')
    stream = sse.EventStream(store.tasks_dir)
    assert sse.decode_token(stream.token) == {record.id: 2}
    assert list(stream.poll()) == []
    with record.events.path.open("ab") as output:
        output.write(b"\n")
    messages = list(stream.poll())
    assert len(messages) == 1 and messages[0][1]["line"] == 3
    resumed = sse.EventStream(store.tasks_dir, messages[0][0])
    assert list(resumed.poll()) == []


@pytest.mark.parametrize(("counts", "changes"), [([1, 1, 2, 2, 3], [2, 3]), ([4] * 5, []), (None, [])])
def test_stream_tick_frames(tmp_path: Path, counts: list[int] | None, changes: list[int]) -> None:
    stream = sse.EventStream(tmp_path)
    out = BytesIO()
    handler = Mock(wfile=out)
    stop = Mock(spec=threading.Event)
    stop.wait.side_effect = [False] * 4 + [True]
    stats = {"last_tick": "2026-12-15T00:00:00+00:00", "last_tick_duration_s": 0.1,
             "last_tick_error": None, "schedule_interval": 5}
    ticks = Mock(side_effect=[dict(stats, tick_count=count) for count in counts]) if counts is not None else None
    sse.write_stream(handler, stream, stop, ticks=ticks)
    ready, *frames = out.getvalue().decode("utf-8").strip().split("\n\n")
    assert ready.splitlines() == [f"id: {stream.token}", "event: ready", f'data: {{"token": "{stream.token}"}}']
    assert len(frames) == len(changes)
    for frame, count in zip(frames, changes):
        event, payload = frame.splitlines()
        assert event == "event: tick"
        assert json.loads(payload.removeprefix("data: ")) == dict(stats, tick_count=count)


def test_scheduler_tick_and_close(config: Config, tmp_path: Path) -> None:
    config.projects["demo"] = Project("demo", tmp_path / "repo", "main", tmp_path / "wt")
    store = TaskStore(config.server.data_dir)
    record = store.create(TaskSpec("T-001", "demo", "Example", [], None, [], [], "", None), "default")
    record.transition(State.QUEUED)
    called = threading.Event()
    calls: list[str] = []

    def launch(candidate: Any) -> int:
        calls.append(candidate.id)
        candidate.transition(State.PREPARING)
        called.set()
        return 123

    server = make_server(config, host="127.0.0.1", port=0, schedule_interval=0.05, launch=launch)
    try:
        assert called.wait(3)
        assert calls == [record.id]
    finally:
        server.server_close()
    assert not server.ticker.is_alive()


def test_scheduler_exception_is_nonfatal(config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from orch.web import server as module

    recovered = threading.Event()
    calls = []

    def schedule(*args: Any, **kwargs: Any) -> list[str]:
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("tick failed")
        recovered.set()
        return []

    monkeypatch.setattr(module.scheduler, "schedule", schedule)
    server = make_server(config, host="127.0.0.1", port=0, schedule_interval=0.05, launch=lambda record: 1)
    try:
        assert recovered.wait(3)
    finally:
        server.server_close()
    assert "tick failed" in capsys.readouterr().err


def test_cli_host_defaults_and_no_schedule(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from orch.web import server as module

    monkeypatch.setattr(cli, "load_config", lambda path: config)
    assert cli.main(["--config", str(config.path), "serve", "--host", "0.0.0.0"]) == 2
    calls = []
    monkeypatch.setattr(module, "serve", lambda *args, **kwargs: calls.append(kwargs))
    assert cli.main(["--config", str(config.path), "serve", "--open", "--no-schedule"]) == 0
    assert calls[0]["host"] == config.server.host and calls[0]["port"] == config.server.port
    assert calls[0]["open_browser"] and calls[0]["schedule_interval"] == 0


def test_serve_interrupt_closes(config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from orch.web import server as module

    closed = []
    opened = []

    class FakeServer:
        server_port = 12345

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(module, "make_server", lambda *args, **kwargs: FakeServer())
    monkeypatch.setattr(module.webbrowser, "open", lambda url: opened.append(url))
    serve(config, host="127.0.0.1", port=0, open_browser=True)
    assert closed and opened == ["http://127.0.0.1:12345/"]
    assert "http://127.0.0.1:12345/" in capsys.readouterr().out


def test_restart_does_not_block_scheduler(config: Config, monkeypatch: pytest.MonkeyPatch,
                                         capsys: pytest.CaptureFixture[str]) -> None:
    from orch.web import server as module

    started = threading.Event()
    ticking = threading.Event()
    release = threading.Event()
    recovered = threading.Event()
    calls = []

    def restart(current: Config, *, abort: threading.Event) -> None:
        calls.append(threading.get_ident())
        if len(calls) == 1:
            started.set()
            release.wait(5)
            raise RuntimeError("demo restart failed")
        recovered.set()

    def schedule(*args: Any, **kwargs: Any) -> list[str]:
        if started.is_set():
            ticking.set()
        return []

    monkeypatch.setattr(module.autopilot, "restart_dead_runs", restart)
    monkeypatch.setattr(module.scheduler, "schedule", schedule)
    server = make_server(config, host="127.0.0.1", port=0, schedule_interval=0.02)
    try:
        assert ticking.wait(3) and len(calls) == 1
        release.set()
        assert recovered.wait(3)
    finally:
        release.set()
        server.server_close()
    assert len(set(calls)) == 1 and not server.restarter.is_alive()
    assert "demo restart failed" in capsys.readouterr().err


def test_autopilot_api_reports_wait(config: Config) -> None:
    directory = config.server.data_dir / "autopilot" / "demo" / "m1"
    directory.mkdir(parents=True)
    waiting = dict(reason="unavailable", until="2099-01-01T00:00:00Z", attempt=2)
    state = dict(project="demo", milestone="M1", status="running", pid=0, waiting=waiting)
    (directory / "state.json").write_text(json.dumps(state), encoding="utf-8")
    with running(config) as server:
        code, _, body = request(server, "/api/autopilot")
        assert code == 200
        assert json.loads(body)[0]["waiting"] == waiting
