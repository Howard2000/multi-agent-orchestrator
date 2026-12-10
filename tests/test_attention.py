"""The TUI and tray use the same task attention rules."""

import pytest

from orch import attention


@pytest.mark.parametrize(("task", "needs_me", "group"), [
    ({"state": "awaiting_review"}, True, "needs me"),
    ({"state": "awaiting_human"}, True, "needs me"),
    ({"state": "coding"}, False, "running"),
    ({"state": "coding", "driver_alive": False}, False, "failed"),
    ({"state": "coding", "driver_dead": True}, True, "failed"),
    ({"state": "queued"}, False, "waiting"),
    ({"state": "review_passed"}, False, "waiting"),
    ({"state": "failed", "alerts": ["budget"]}, True, "failed"),
    ({"state": "merged", "alerts": ["audit"]}, False, "merged"),
])
def test_attention(task: dict, needs_me: bool, group: str) -> None:
    assert attention.needs_me(task) is needs_me
    assert attention.light_group(task) == group


def test_tui_attention_imports() -> None:
    from orch.tui.view import light_group, needs_me

    assert light_group is attention.light_group
    assert needs_me is attention.needs_me
