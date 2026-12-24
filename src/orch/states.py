"""Task lifecycle and its permitted transitions."""

from enum import Enum


class State(str, Enum):
    DRAFT = "draft"
    QUEUED = "queued"
    PREPARING = "preparing"
    CODING = "coding"
    CHECKING = "checking"
    BUILDING = "building"
    TESTING = "testing"
    FIXING = "fixing"
    AUTO_REVIEW = "auto_review"
    AWAITING_REVIEW = "awaiting_review"
    CHANGES_REQUESTED = "changes_requested"
    REVIEW_PASSED = "review_passed"
    AWAITING_HUMAN = "awaiting_human"
    APPROVED = "approved"
    MERGED = "merged"
    FAILED = "failed"
    ABANDONED = "abandoned"


TERMINAL: frozenset[State] = frozenset({State.MERGED, State.FAILED, State.ABANDONED})

_TARGETS: dict[State, frozenset[State]] = {
    State.DRAFT: frozenset({State.QUEUED}),
    State.QUEUED: frozenset({State.PREPARING}),
    State.PREPARING: frozenset({State.CODING}),
    State.CODING: frozenset({State.CHECKING, State.BUILDING, State.TESTING, State.AUTO_REVIEW, State.AWAITING_REVIEW}),
    State.CHECKING: frozenset({State.FIXING, State.AUTO_REVIEW, State.AWAITING_REVIEW}),
    State.BUILDING: frozenset({State.TESTING, State.FIXING, State.AUTO_REVIEW, State.AWAITING_REVIEW}),
    State.TESTING: frozenset({State.FIXING, State.AUTO_REVIEW, State.AWAITING_REVIEW}),
    State.FIXING: frozenset({State.CHECKING, State.BUILDING, State.TESTING, State.AWAITING_REVIEW}),
    State.AUTO_REVIEW: frozenset({State.AWAITING_REVIEW}),
    State.AWAITING_REVIEW: frozenset({State.REVIEW_PASSED, State.CHANGES_REQUESTED}),
    State.CHANGES_REQUESTED: frozenset({State.CODING}),
    State.REVIEW_PASSED: frozenset({State.AWAITING_HUMAN}),
    State.AWAITING_HUMAN: frozenset({State.APPROVED, State.MERGED, State.CHANGES_REQUESTED}),
    # Automatic integration can conflict or fail verification after the approval commit.
    State.APPROVED: frozenset({State.MERGED, State.ABANDONED, State.FAILED}),
    State.FAILED: frozenset({State.QUEUED}),  # reopen verifies before another worker turn
}


class InvalidTransition(Exception):
    """A transition outside the task lifecycle."""


def allowed_targets(src: State) -> frozenset[State]:
    targets = _TARGETS.get(src, frozenset())
    if src not in TERMINAL and src != State.APPROVED:
        targets = targets | {State.FAILED, State.ABANDONED}
    return targets


def check_transition(src: State, dst: State) -> None:
    if dst not in allowed_targets(src):
        raise InvalidTransition(f"Invalid state transition: {src.value} -> {dst.value}")
