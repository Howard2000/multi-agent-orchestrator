"""Shared task attention rules for the TUI and tray."""

from typing import Any

from orch.scheduler import RUNNING_STATES, WAITING_STATES
from orch.states import State


def needs_me(task: dict[str, Any]) -> bool:
    # A finished task's historical alerts (e.g. it once went over budget) need no action.
    if task["state"] in {State.APPROVED, State.MERGED, State.ABANDONED}:
        return False
    return (task["state"] in {State.AWAITING_HUMAN, State.AWAITING_REVIEW}
            or bool(task.get("driver_dead") or task.get("over_budget") or task.get("audit_warnings"))
            or bool({"audit", "budget", "over_budget", "audit_warning", "driver_dead",
                     "needs_human"}.intersection(task.get("alerts", []))))


def light_group(task: dict[str, Any]) -> str:
    state = task["state"]
    if state == State.FAILED or (state in RUNNING_STATES and (
            task.get("driver_dead") or task.get("driver_alive") is False
            or "driver_dead" in task.get("alerts", []))):
        return "failed"
    if needs_me(task):
        return "needs me"
    if state in RUNNING_STATES:
        return "running"
    if state in WAITING_STATES or state == State.REVIEW_PASSED:
        return "waiting"
    return state
