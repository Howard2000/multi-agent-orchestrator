"""Packaged, offline board assets and their real HTTP route contract."""

from collections.abc import Iterator
from html.parser import HTMLParser
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from importlib.resources import files
import json
from pathlib import Path
import re
import shutil
import subprocess
import threading

import pytest

from orch.config import Config, Limits, Project, Routing, ServerConfig
from orch.web import api
from orch.web.server import make_server


ASSETS = files("orch").joinpath("assets", "web")
ASSET_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
}


class PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[dict[str, str | None]] = []
        self.stylesheets: list[str | None] = []
        self.inline_scripts: list[str] = []
        self.event_attributes: list[str] = []
        self.in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        self.event_attributes.extend(name for name, _ in attrs if name.lower().startswith("on"))
        if tag == "script":
            self.scripts.append(values)
            self.in_script = True
        if tag == "link" and values.get("rel") == "stylesheet":
            self.stylesheets.append(values.get("href"))

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.in_script = False

    def handle_data(self, data: str) -> None:
        if self.in_script and data.strip():
            self.inline_scripts.append(data)


@pytest.fixture
def board_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ThreadingHTTPServer]:
    data_dir = tmp_path / "data"
    record_dir = data_dir / "tasks" / "T-1"
    record_dir.mkdir(parents=True)
    meta = {
        "id": "T-1", "title": "测试任务", "project": "demo", "profile": "default",
        "state": "merged", "round": 1, "created": "2026-01-01T00:00:00+00:00",
        "updated": "2026-01-01T00:01:00+00:00", "tokens_billable": 1250,
    }
    (record_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    event = {"task": "T-1", "ts": meta["updated"], "type": "state", "to": "merged"}
    (record_dir / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    for category in ("rounds", "reviews"):
        (record_dir / category).mkdir()
        (record_dir / category / "r1.md").write_text("测试结果", encoding="utf-8")
    project = Project(name="demo", repo=tmp_path, base_branch="main",
                      worktree_root=tmp_path / "worktrees", planning_dir=tmp_path)
    plans = tmp_path / "plans"
    plans.mkdir()
    (plans / "demo.yaml").write_text(
        "project: demo\nmilestones: []\ntasks: []\n", encoding="utf-8")
    config = Config(path=tmp_path / "orch.yaml", server=ServerConfig(data_dir=data_dir),
                    workers={}, profiles={}, ab_set=[], routing=Routing(rules=[], default="default"),
                    limits=Limits(), projects={"demo": project})

    def fake_diff(config: Config, store: object, task_id: str, *, stat: bool = False) -> str:
        # Exercise HTTP dispatch without requiring a git checkout or subprocess.
        return "1 file changed\n" if stat else "--- a/file\n+++ b/file\n+内容\n"

    monkeypatch.setattr(api, "task_diff", fake_diff)
    server = make_server(config, host="127.0.0.1", port=0, schedule_interval=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def request(server: ThreadingHTTPServer, path: str, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


@pytest.mark.parametrize("name", ASSET_TYPES)
def test_packaged_assets_served(board_server: ThreadingHTTPServer, name: str) -> None:
    resource = ASSETS.joinpath(name)
    assert resource.is_file()
    path = "/" if name == "index.html" else f"/static/{name}"
    status, headers, body = request(board_server, path)
    assert status == 200
    assert headers["Content-Type"] == ASSET_TYPES[name]
    assert body == resource.read_bytes()
    assert headers["X-Content-Type-Options"] == "nosniff"
    if name == "index.html":
        assert headers["Content-Security-Policy"] == "default-src 'self'; style-src 'self' 'unsafe-inline'"


def test_offline_and_csp_safe_assets() -> None:
    sources = {name: ASSETS.joinpath(name).read_text(encoding="utf-8-sig") for name in ASSET_TYPES}
    for source in sources.values():
        assert not re.search(r"https?://", source, re.IGNORECASE)
        assert not re.search(r"\bon\w+\s*=", source, re.IGNORECASE)
    page = PageParser()
    page.feed(sources["index.html"])
    assert any(script.get("src") == "/static/app.js" for script in page.scripts)
    assert "/static/style.css" in page.stylesheets
    assert not page.inline_scripts
    assert not page.event_attributes
    script = sources["app.js"]
    assert 'approved: "approved · not merged"' in script
    assert '[stateNames.approved, ["approved"]]' in script
    assert not re.search(r"\binnerHTML\s*=", script)
    assert not re.search(r"\beval\s*\(", script)
    assert not re.search(r"\bnew\s+Function\b", script)


def api_literals() -> list[str]:
    script = ASSETS.joinpath("app.js").read_text(encoding="utf-8-sig")
    # Replace interpolation before scanning, so expressions may contain quotes.
    normalized = re.sub(r"\$\{[^}]+\}", "PLACEHOLDER", script)
    return sorted(set(re.findall(r"[\"'`](/api/[^\"'`\s]*)[\"'`]", normalized)))


@pytest.mark.parametrize("literal", api_literals())
def test_api_literals_reach_real_handlers(board_server: ThreadingHTTPServer, literal: str) -> None:
    path, separator, query = literal.partition("?")
    parts = path.split("/")
    replacements = {("tasks", 3): "T-1", ("tasks", 5): "rounds", ("tasks", 6): "r1.md",
                    ("projects", 3): "demo"}
    for index, part in enumerate(parts):
        if part == "PLACEHOLDER":
            # An unexpected new route fails here instead of being silently skipped.
            parts[index] = replacements[(parts[2], index)]
    query = query.replace("PLACEHOLDER", "e30" if parts[2] == "stream" else "0")
    target = "/".join(parts) + (separator + query if separator else "")
    # HEAD exercises stream dispatch without keeping an SSE connection open.
    status, headers, body = request(board_server, target, "HEAD" if parts[2] == "stream" else "GET")
    assert status == 200, (literal, target, body.decode("utf-8", errors="replace"))
    assert headers["Content-Type"].startswith(("application/json", "text/plain", "text/event-stream"))
    if "/files/rounds/" in target:
        assert request(board_server, target.replace("/rounds/", "/reviews/"))[0] == 200


def test_api_literal_scan_is_nonempty() -> None:
    assert {"/api/config", "/api/tasks", "/api/agents", "/api/stream"} <= set(api_literals())
    assert any("/projects/" in path for path in api_literals())
    assert any("/files/" in path for path in api_literals())


def test_javascript_syntax() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on PATH")
    result = subprocess.run([node, "--check", str(ASSETS.joinpath("app.js"))],
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


def test_live_event_recovery_and_log_limit() -> None:
    """Exercise async races with a tiny DOM/transport fake; no browser required."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on PATH")
    harness = r'''
const assert = require("node:assert/strict");
class FakeNode {
  constructor(fragment = false) {
    this.children = [];
    this.fragment = fragment;
    this.scrollTop = 0;
    this.clientHeight = 10;
    this.classList = {toggle() {}};
  }
  append(...nodes) {
    for (const node of nodes) {
      if (node.fragment) this.append(...node.children);
      else { node.parent = this; this.children.push(node); }
    }
  }
  get firstElementChild() { return this.children[0]; }
  get lastElementChild() { return this.children.at(-1); }
  get scrollHeight() { return this.children.length; }
  getBoundingClientRect() { return {height: 1}; }
  remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); }
  addEventListener() {}
}
const elements = new Map();
global.document = {
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, new FakeNode());
    return elements.get(id);
  },
  createElement() { return new FakeNode(); },
  createDocumentFragment() { return new FakeNode(true); }
};
global.window = {addEventListener() {}};
global.location = {hash: "#/task/T-1"};
global.localStorage = {getItem() { throw new Error("disabled"); }};
const timers = new Map();
let timerId = 0;
global.setTimeout = (fn, delay) => { timers.set(++timerId, {fn, delay}); return timerId; };
global.clearTimeout = id => timers.delete(id);
const sources = [];
global.EventSource = class {
  constructor(url) { this.url = url; this.handlers = {}; this.closed = false; sources.push(this); }
  close() { this.closed = true; }
  addEventListener(name, handler) { this.handlers[name] = handler; }
};
'''
    checks = r'''
async function checks() {
  const ctx = {id: "T-1", view: "task", events: [], pending: [], cursor: 0,
    eventsReady: false, syncing: false, needSync: false, log: new FakeNode(),
    controller: new AbortController()};
  current = ctx;
  const event = n => ({ts: "2026-01-01T00:00:00Z", type: "codex_event", kind: "command", cmd: `cmd-${n}`});
  let resolveFetch;
  global.fetch = () => new Promise(resolve => { resolveFetch = resolve; });
  const initial = syncEvents(ctx);
  acceptEvent(ctx, {line: 1, event: event(1)});
  acceptEvent(ctx, {line: 2, event: event(2)});
  resolveFetch({ok: true, json: async () => ({events: [event(1)], next: 1})});
  await initial;
  assert.equal(ctx.cursor, 2);
  assert.deepEqual(ctx.events.map(e => e.cmd), ["cmd-1", "cmd-2"]);
  acceptEvent(ctx, {line: 2, event: event(2)});
  assert.equal(ctx.log.children.length, 2, "replayed SSE must not duplicate rows");

  let rejectFetch;
  global.fetch = () => new Promise((resolve, reject) => { rejectFetch = reject; });
  const failed = syncEvents(ctx);
  acceptEvent(ctx, {line: 4, event: event(4)});
  rejectFetch(new Error("offline"));
  await assert.rejects(failed, /offline/);
  assert.equal(ctx.cursor, 2, "failed catch-up must retain the earlier cursor");
  assert.equal(ctx.pending.length, 1);
  global.fetch = async () => ({ok: true, json: async () => ({events: [event(3), event(4)], next: 4})});
  await syncEvents(ctx);
  assert.deepEqual(ctx.events.map(e => e.cmd), ["cmd-1", "cmd-2", "cmd-3", "cmd-4"]);
  assert.equal(ctx.pending.length, 0);

  ctx.log = new FakeNode();
  appendLog(ctx, Array.from({length: 2005}, (_, i) => event(i)));
  assert.equal(ctx.log.children.length, 2000);
  assert.match(ctx.log.firstElementChild.textContent, /cmd-5$/);
  assert.equal(ctx.log.scrollTop, ctx.log.scrollHeight, "follow new output when at bottom");
  ctx.log.scrollTop = 100;
  appendLog(ctx, [event(2005)]);
  assert.equal(ctx.log.children.length, 2000);
  assert.equal(ctx.log.scrollTop, 99, "retain the visible row when older rows are trimmed");

  current = null;
  document.getElementById("connection").append(new FakeNode(), new FakeNode());
  lastToken = "resume-token";
  connect();
  assert.equal(sources.at(-1).url, "/api/stream?since=resume-token");
  for (const delay of [1000, 2000, 5000, 10000, 10000]) {
    const source = sources.at(-1);
    source.handlers.error();
    assert.equal(source.closed, true);
    const timer = timers.get(reconnectTimer);
    assert.equal(timer.delay, delay);
    timer.fn();
    assert.equal(sources.filter(item => !item.closed).length, 1);
  }
  sources.at(-1).handlers.ready({lastEventId: "new-token"});
  assert.equal(lastToken, "new-token");
  sources.at(-1).handlers.error();
  assert.equal(timers.get(reconnectTimer).delay, 1000, "ready resets the backoff");
}
checks().catch(error => { console.error(error); process.exitCode = 1; });
'''
    script = ASSETS.joinpath("app.js").read_text(encoding="utf-8-sig")
    # Keep bootstrap disabled; invoke the same production helpers with fake I/O.
    script, count = re.subn(r"\nstart\(\);\s*$", "\n", script)
    assert count == 1
    result = subprocess.run([node], input=harness + script + checks, capture_output=True,
                            text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
