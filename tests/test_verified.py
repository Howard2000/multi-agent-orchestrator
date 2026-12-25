from dataclasses import asdict, fields, replace
import hashlib
from datetime import UTC, datetime, timedelta
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from orch import prepare, verified
from orch.config import CheckSpec
from orch.states import State
from orch.worktree import commit_tree, open_worktree
from test_pipeline import PipelineEnv, pipeline_env, set_acceptance, unstable_command


@pytest.mark.parametrize("flaky", [False, True])
@pytest.mark.parametrize("first", [False, True])
def test_requested_check_verification(pipeline_env: PipelineEnv, flaky: bool, first: bool) -> None:
    env = pipeline_env
    project = env.config.project("demo")
    unit = CheckSpec("unit", env.command)
    balance = CheckSpec("balance", unstable_command(env, int(flaky)), run="requested", retry=1)
    project.checks = [balance, unit] if first else [unit, balance]
    set_acceptance(env, ["check: balance"])
    record = env.run()
    assert record.state == State.AWAITING_REVIEW
    extra, required = record.events.read({"check"})[::1 if first else -1]
    assert extra.get("flaky", False) == flaky and required["ok"]
    wt = open_worktree(project.repo, Path(record.meta["worktree"]), record.meta["branch"],
                       record.meta["base_commit"])
    tree = commit_tree(wt, exclude=set(), exclude_globs=[])
    digest = prepare.digest(project.prepare, wt.path)
    prior = verified.find(env.config.server.data_dir, project.name, tree, [unit], digest)
    if flaky or first:
        assert prior is None and not (env.config.server.data_dir / "verified").exists()
    else:
        assert prior and prior.task == record.id
        assert verified.find(env.config.server.data_dir, project.name, tree, project.check_list(), digest) == prior


def test_key_includes_all_check_fields_and_context(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = CheckSpec("lint", "demo"), CheckSpec("unit", "demo")
    checks = [first, second]
    monkeypatch.setattr(verified.platform, "node", lambda: "demo")
    key = verified.key("tree", checks, "digest")
    assert len(bytes.fromhex(key)) == 32
    assert key == verified.key("tree", [replace(first), replace(second)], "digest")
    assert key != verified.key("other", checks, "digest")
    assert key != verified.key("tree", checks[::-1], "digest")
    assert key != verified.key("tree", checks, "other")
    for field in fields(first):
        changes: dict[str, Any] = {field.name: "different"}
        changed = replace(first, **changes)
        assert key != verified.key("tree", [changed, second], "digest"), field.name
    monkeypatch.setattr(verified.platform, "node", lambda: "cpp-app")
    assert key != verified.key("tree", checks, "digest")


def test_expiry_and_project_cleanup(tmp_path: Path) -> None:
    checks = [CheckSpec("unit", "demo")]
    args = (tmp_path, "demo/toy", "a" * 40, checks, "digest")
    verified.write(*args, task="A", round=1, source="task")
    path, = (tmp_path / "verified/demo%2Ftoy").glob("*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert verified.find(*args) == verified.Record(**data)
    data["ts"] = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    path.write_text(json.dumps(data), encoding="utf-8")
    assert verified.find(*args) is None
    verified.write(tmp_path, "cpp-app", "b" * 40, checks, "digest", task="B", round=2, source="task")
    assert path.exists()
    verified.write(tmp_path, "demo/toy", "b" * 40, checks, "digest", task="B", round=2, source="integration")
    assert not path.exists()


def test_bad_records_are_misses(tmp_path: Path) -> None:
    args = (tmp_path, "demo", "a" * 40, [CheckSpec("lint", "demo")], "digest")
    assert verified.find(*args) is None
    verified.write(*args, task="A", round=1, source="task")
    path, = (tmp_path / "verified/demo").glob("*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    for change in (dict(tree="b" * 40), dict(round=True), dict(task=None), dict(source="other"),
                   dict(ts="bad"), dict(ts="2026-01-01"), dict(ts=None)):
        path.write_text(json.dumps(data | change), encoding="utf-8")
        assert verified.find(*args) is None
    for bad in (b"{", b"{}", b"[]", b"\xff"):
        path.write_bytes(bad)
        assert verified.find(*args) is None


def test_write_error_only_warns(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (tmp_path / "verified").touch()
    with caplog.at_level(logging.WARNING):
        verified.write(tmp_path, "demo", "a" * 40, [CheckSpec("lint", "demo")], "digest",
                       task="A", round=1, source="task")
    assert "verification record" in caplog.text


def test_old_verification_not_found(tmp_path: Path) -> None:
    args = tmp_path, "demo", "tree", [CheckSpec("unit", "demo")], "digest"
    verified.write(*args, task="A", round=1, source="task")
    path, = (tmp_path / "verified/demo").glob("*.json")
    old = ["tree", [asdict(args[3][0])], "digest", verified.platform.node()]
    digest = hashlib.sha256(json.dumps(old, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    path.rename(path.with_name(f"{digest}.json"))
    assert verified.find(*args) is None
