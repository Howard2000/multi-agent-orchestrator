"""Pytest collection hooks for fast/slow test layering."""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_orch_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep CLI skill refresh and inherited subprocesses away from the user's setup record."""
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / ".orch-home"))


_SLOW_FILES = frozenset({
    "test_agy_setup.py",
    "test_antigravity_worker.py",
    "test_approve.py",
    "test_autopilot.py",
    "test_check_public.py",
    "test_claude_code.py",
    "test_cli.py",
    "test_codex.py",
    "test_doctor.py",
    "test_hook_deny_approve.py",
    "test_integration.py",
    "test_locks.py",
    "test_merge_dir.py",
    "test_merge_op.py",
    "test_ops.py",
    "test_pipeline.py",
    "test_planner.py",
    "test_project_setup.py",
    "test_recovery.py",
    "test_reopen.py",
    "test_review.py",
    "test_runner.py",
    "test_scheduler.py",
    "test_server.py",
    "test_tray.py",
    "test_tui.py",
    "test_tui_gantt.py",
    "test_tui_settings.py",
    "test_tui_wizard.py",
    "test_web_api.py",
    "test_web_assets.py",
    "test_web_server.py",
    "test_web_write.py",
    "test_worktree.py",
})


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    slow = pytest.mark.slow
    for item in items:
        if Path(item.fspath).name in _SLOW_FILES:
            item.add_marker(slow)
