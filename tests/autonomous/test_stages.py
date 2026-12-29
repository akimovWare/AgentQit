"""One host journal, replayed through the public SDK without performing work."""

import pytest

from qa_autonomous.sdk.stages import Observation, Proposal, Refusal, StageEvent, Work, project
from qa_runtime.errors import RuntimeFailure

WORK = Work(turn=3, active="explore", sources_ready=True, criteria_ready=True, design_ready=True, required=("A",))
DESIGN = StageEvent(stage="design", status="completed", revision="v1", order=1, turn=1, reason="Checks bound")
READ = Observation(kind="fact", ref="f", check="A", revision="v1", order=2, turn=2, eligible=True, role="verification")
RISK = Observation(kind="question", ref="q", check="A", revision="v1", order=3, turn=2, eligible=True)
RETURN = Proposal(stage="design", check="A", action="revisit", ref="q", reason="Cover another reader")


def test_ordered_refusals_do_not_consume_a_new_basis_or_budget():
    history = (DESIGN, READ, RISK)
    state = project(iter(history), revision="v1", budget=1, work=WORK)
    assert state.next().stage == "explore"
    assert state.bases("design", "A") == ("f", "q")
    wrong = RETURN.model_copy(update={"check": "B"})
    result = state.decide((wrong, RETURN, RETURN))
    assert result.outcomes == (
        Refusal(proposal=wrong, reason="FRESH_BASIS_REQUIRED"),
        RETURN,
        Refusal(proposal=RETURN, reason="DUPLICATE_PROPOSAL"),
    )
    assert result.accepted == (RETURN,)
    assert result.priority.stage == "design"
    assert result.events[0].ref == "q"
    saved = StageEvent.model_validate_json(result.events[0].model_dump_json())
    resumed = project((*history, saved), revision="v1", budget=1, work=Work(**(WORK.model_dump() | {"active": None})))
    assert resumed.next().stage == "design"
    assert resumed.bases("design", "A") == ()
    assert resumed.propose(RETURN).rejected[0].reason == "FRESH_BASIS_REQUIRED"


def test_current_turn_question_blocks_omission_but_cannot_justify_a_return_yet():
    state = project((DESIGN, READ, RISK), revision="v1", budget=2, work=WORK.model_copy(update={"turn": 2}))
    assert state.bases("design", "A") == ("f",)
    skip = Proposal(stage="explore", action="skip", check=None, reason="Only one reader")
    assert state.propose(skip).rejected[0].reason == "EXPLORATION_NOT_READY"
    ready = project((DESIGN, READ), revision="v1", budget=1, work=WORK)
    assert ready.propose(skip).events[0].status == "skipped"


@pytest.mark.parametrize("changes", [{"revision": "old"}, {"role": "finding"}, {"eligible": False}])
def test_unconfirmed_observations_cannot_verify_a_check(changes):
    state = project((DESIGN, READ.model_copy(update=changes)), revision="v1", budget=1, work=WORK)
    assert state.next().stage == "execute"
    assert state.next().targets == ("A",)


@pytest.mark.parametrize("revision", [None, "", " "])
def test_revision_is_required(revision):
    with pytest.raises(RuntimeFailure) as error:
        project((DESIGN, READ), revision=revision, budget=3, work=WORK)
    assert error.value.code == "INVALID_STAGE_INPUT"


def test_one_verified_receipt_can_cover_multiple_obligations_without_widening_its_scope():
    receipt = Observation(**(READ.model_dump() | {"verifies": ("A", "B")}))
    work = WORK.model_copy(update={"required": ("A", "B")})
    state = project((DESIGN, receipt), revision="v1", budget=1, work=work)
    assert state.next().stage == "explore"
    assert state.bases("design", "A") == ("f",)
    assert state.bases("design", "B") == ()
    with pytest.raises(ValueError):
        Proposal(**(RETURN.model_dump() | {"verifies": ("B",)}))
    for changes in ({"role": "finding"}, {"verifies": ("A", "A")}):
        with pytest.raises(ValueError):
            Observation(**(receipt.model_dump() | changes))
