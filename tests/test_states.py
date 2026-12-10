import pytest

from orch.states import TERMINAL, InvalidTransition, State, allowed_targets, check_transition


EXPECTED = {
    "draft": "queued",
    "queued": "preparing",
    "preparing": "coding",
    "coding": "building testing auto_review awaiting_review",
    "building": "testing fixing auto_review awaiting_review",
    "testing": "fixing auto_review awaiting_review",
    "fixing": "building testing awaiting_review",
    "auto_review": "awaiting_review",
    "awaiting_review": "review_passed changes_requested",
    "changes_requested": "coding",
    "review_passed": "awaiting_human",
    "awaiting_human": "approved merged changes_requested",
    "approved": "merged abandoned failed",
    "failed": "queued",
    "merged": "",
    "abandoned": "",
}


@pytest.mark.parametrize("src", State)
def test_exact_transitions(src: State) -> None:
    expected = {State(name) for name in EXPECTED[src.value].split()}
    if src.value not in {"approved", "merged", "failed", "abandoned"}:
        expected.update({State.FAILED, State.ABANDONED})
    assert isinstance(allowed_targets(src), frozenset)
    assert allowed_targets(src) == expected
    for dst in State:
        if dst in expected:
            assert check_transition(src, dst) is None
        else:
            with pytest.raises(InvalidTransition) as error:
                check_transition(src, dst)
            assert src.value in str(error.value)
            assert dst.value in str(error.value)


def test_states_and_terminal() -> None:
    assert {state.value for state in State} == EXPECTED.keys()
    assert all(state.value == state.name.lower() for state in State)
    assert TERMINAL == frozenset({State.MERGED, State.FAILED, State.ABANDONED})
