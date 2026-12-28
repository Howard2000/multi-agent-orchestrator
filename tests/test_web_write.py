"""Authenticated loopback HTTP writes and the L1 route boundary."""

import http.client
import inspect
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from orch.config import Config
from orch.server_state import read_state
from orch.states import State
from orch.store import TaskStore
from orch.worktree import git
from orch.web import server as web

from test_ops import config, launch, spec, store
from test_web_server import running


def post(server: Any, path: str, body: object, *, token: str | None = "secret",
         content_type: str = "application/json", timeout: float = 3,
         **headers: str) -> tuple[int, dict[str, str], dict]:
    headers["Content-Type"] = content_type
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)
    try:
        connection.request("POST", path, data, headers)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), json.loads(response.read())
    finally:
        connection.close()


def test_write_operations(config: Config, store: TaskStore, spec: Path) -> None:
    with running(config, token="secret", launch=launch) as server:
        config.limits.max_parallel_workers = 0
        git(["branch", "topic/api"], config.project("demo").repo)
        body = {"spec": str(spec), "ignore_deps": True, "profile": "other", "base_branch": "topic/api"}
        status, _, submitted = post(server, "/api/v1/tasks", body,
                                    Origin=f"http://127.0.0.1:{server.server_port}")
        record = store.load("T-1")
        assert status == 201 and submitted == {
            "id": "T-1", "state": "queued", "pid": None, "waiting": True,
            "busy": 0, "limit": 0, "log": str(record.dir / "driver.log"),
        }
        assert record.meta["profile"] == "other" and record.meta["base_branch"] == "topic/api"
        assert post(server, "/api/v1/tasks", body)[0] == 409
        config.limits.max_parallel_workers = 1
        status, _, scheduled = post(server, "/api/v1/schedule", {})
        assert status == 200 and scheduled == {"launched": [record.id], "busy": 0, "limit": 1}
        record = store.load(record.id)
        record.update(worktree=str(spec.parent))
        record.transition(State.FAILED, reason="failed")
        status, _, reopened = post(server, "/api/v1/tasks/T-1/reopen", {"reason": "retry", "profile": "default"})
        assert status == 200 and reopened == {
            "id": "T-1", "state": "preparing", "pid": 123, "waiting": False,
            "busy": 0, "limit": 1, "log": submitted["log"],
        }
        status, _, error = post(server, "/api/v1/tasks/T-1/reopen", {})
        assert status == 409 and "cannot reopen" in error["error"]
        status, _, aborted = post(server, "/api/v1/tasks/T-1/abort", {})
        assert status == 200 and aborted == {"id": "T-1", "state": "abandoned", "requested": False}
        events = record.events.read({"human"})
        assert [(event["action"], event["by"]) for event in events] == [
            ("submit", "api"), ("reopen", "api"), ("abort", "api"),
        ]
        assert (events[1]["profile_from"], events[1]["profile_to"]) == ("other", "default")


@pytest.mark.parametrize(("claimed", "recorded"), [
    ("tui", "tui"), ("cli", "api"), ("auto", "api"), ("TUI", "api"), (None, "api"),
])
def test_write_attribution_header(config: Config, store: TaskStore, spec: Path,
                                  claimed: str | None, recorded: str) -> None:
    # Only the whitelisted TUI attribution is honoured; nothing can claim cli/auto.
    with running(config, token="secret", launch=launch) as server:
        config.limits.max_parallel_workers = 0
        headers = {} if claimed is None else {"X-Orch-By": claimed}
        # The response waits for Git and task-store writes, which can be slow on Windows.
        status, _, _ = post(server, "/api/v1/tasks", {"spec": str(spec), "ignore_deps": True},
                            timeout=30, **headers)
        assert status == 201
        assert store.load("T-1").events.read({"human"})[-1]["by"] == recorded


def test_write_guards(config: Config) -> None:
    path = "/api/v1/schedule"
    with running(config, token="secret") as server:
        for token in (None, "wrong", "secrèt"):
            status, headers, body = post(server, path, {}, token=token)
            assert status == 401 and headers["WWW-Authenticate"] == "Bearer" and body["error"]
        assert post(server, path, {}, Host="evil.test")[0] == 403
        assert post(server, path, {}, Origin="http://example.org")[0] == 403
        assert post(server, path, {}, content_type="text/plain")[0] == 415
        for raw in (b"broken", b"[]", b"null", b'{"extra": 1}', b"\xff"):
            assert post(server, path, raw)[0] == 400
        assert post(server, path, b"{}".ljust(65536))[0] == 200
        assert post(server, path, b"{}".ljust(65537))[0] == 413
        for body in ({}, {"spec": 1}, {"spec": "x", "ignore_deps": 1},
                     {"spec": "x", "profile": None}, {"spec": "x", "extra": 1}):
            assert post(server, "/api/v1/tasks", body)[0] == 400
        for action in ("abort", "reopen"):
            assert post(server, f"/api/v1/tasks/missing/{action}", {})[0] == 404
            assert post(server, f"/api/v1/tasks/../{action}", {})[0] == 400
            assert post(server, f"/api/v1/tasks/missing/{action}", {"reason": 1})[0] == 400
        assert post(server, "/api/v1/tasks", {"spec": str(config.path)})[0] == 400
        assert post(server, "/api/tasks", {})[0] == 405
        assert post(server, "/api/v1/tasks/T-1/events", {})[0] == 405
    with running(config) as server:
        status, headers, _ = post(server, path, {})
        assert status == 401 and headers["WWW-Authenticate"] == "Bearer"


def test_l2_routes_absent(config: Config, spec: Path) -> None:
    with running(config, token="secret", launch=launch) as server:
        assert post(server, "/api/v1/tasks", {"spec": str(spec), "ignore_deps": True}, timeout=30)[0] == 201
        for action in ("approve", "merge", "mark-merged", "clean"):
            assert post(server, f"/api/v1/tasks/T-1/{action}", {})[0] == 404


def test_write_routes_contain_no_l2_operations() -> None:
    routes = inspect.getsource(web._write_route)
    for action in ("approve", "merge", "mark_merged", "clean"):
        assert action not in routes


def test_published_token_authenticates_writes(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    def serve_once(server: web._Server) -> None:
        state = read_state(config.server.data_dir)
        assert state is not None
        server.timeout = 3
        handler = threading.Thread(target=server.handle_request)
        handler.start()
        try:
            assert post(server, "/api/v1/schedule", {}, token=state.token)[0] == 200
        finally:
            handler.join(timeout=4)
        assert not handler.is_alive()

    monkeypatch.setattr(web._Server, "serve_forever", serve_once)
    assert web.run_server(config, host="127.0.0.1", port=0, schedule_interval=0) == 0


def test_submit_after_home_setup_approval(config: Config, store: TaskStore, spec: Path,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    from orch import onboarding
    from orch.config import load_config

    monkeypatch.setenv("ORCH_HOME", str(config.path.parent))
    text = """version: 1
server: {data_dir: data}
codex: {wrapper: codex}
profiles: {default: {}}
projects:
  demo:
    repo: repo
    worktree_root: wt
    base_branch: main
    checks: [{name: types, cmd: demo, timeout_sec: 60}]
"""
    config.path.write_text(text, encoding="utf-8")
    original = load_config(config.path)
    assert onboarding.review(config.path, "demo").apply()
    body = {"spec": str(spec), "ignore_deps": True}
    with running(original, token="secret", launch=launch) as server:
        config.path.write_text(text.replace("timeout_sec: 60", "timeout_sec: 90"), encoding="utf-8")
        status, _, error = post(server, "/api/v1/tasks", body, timeout=30)
        assert status == 400 and "commands_not_approved" in error["error"]
        assert not store.exists("T-1")
        assert onboarding.review(config.path, "demo").apply()
        status, _, submitted = post(server, "/api/v1/tasks", body, timeout=30, **{"X-Orch-By": "tui"})
        assert status == 201 and submitted["id"] == "T-1"
        assert store.load("T-1").events.read({"human"})[-1]["by"] == "tui"
        config.path.write_text(text.replace("data_dir: data", "data_dir: other"), encoding="utf-8")
        status, _, error = post(server, "/api/v1/tasks", body, timeout=30)
        assert status == 400 and "Restart the server" in error["error"]
