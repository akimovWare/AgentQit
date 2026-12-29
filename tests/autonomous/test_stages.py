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


def view(*events, budget=1, **facts):
    return project(events, revision="v1", budget=budget, work=Work(**(WORK.model_dump() | facts)))


COMPLETE = Proposal(stage="execute", check=None, action="complete", reason="Receipts confirmed")
SKIP = Proposal(stage="explore", check=None, action="skip", reason="No other reader is available")
BRIEF = Proposal(stage="report", check=None, action="skip", reason="Show just the receipts")
CRITERIA = DESIGN.model_copy(update={"stage": "criteria"})
BACK = RETURN.model_copy(update={"stage": "criteria"})


def test_one_turn_can_close_execution_and_decline_exploration_but_audit_stays_mandatory():
    state = view(DESIGN, READ, active="execute")
    result = state.decide((COMPLETE, SKIP, SKIP))
    assert result.accepted == (COMPLETE, SKIP)
    assert result.rejected == (Refusal(proposal=SKIP, reason="DUPLICATE_PROPOSAL"),)
    assert [e.status for e in result.events] == ["completed", "skipped"]
    resumed = view(DESIGN, READ, *result.events, active=None)
    assert resumed.next().stage == "audit"
    assert resumed.propose(SKIP).rejected[0].reason == "SKIP_NOT_AVAILABLE"
    assert resumed.propose(Proposal(stage="audit", check=None, action="skip")).rejected


def test_return_takes_priority_over_choices_without_erasing_earlier_refusals():
    state = view(CRITERIA, READ, active="execute")
    invalid = SKIP.model_copy(update={"reason": " "})
    back = BACK.model_copy(update={"ref": "f"})
    result = state.decide((invalid, COMPLETE, BRIEF, SKIP, back, COMPLETE))
    assert result.priority.stage == "criteria"
    assert result.accepted == (BRIEF, back)
    assert [r.reason for r in result.rejected] == [
        "REASON_REQUIRED",
        "SUPERSEDED_BY_REVISIT",
        "SUPERSEDED_BY_REVISIT",
        "REVISIT_PENDING",
    ]
    assert [e.order for e in result.events] == [3, 4]
    assert view(CRITERIA, READ, *result.events, active=None).next() == result.priority


def test_a_fresh_return_is_possible_while_actions_and_obligations_are_pending():
    state = view(CRITERIA, READ, RISK, active="execute", required=("A", "B"), pending_actions=("read",))
    result = state.decide((COMPLETE, SKIP, BACK))
    assert result.accepted == (BACK,)
    assert result.priority.stage == "criteria"
    assert [r.reason for r in result.rejected] == ["OPEN_OBLIGATIONS", "EXPLORATION_NOT_READY"]
    exhausted = view(CRITERIA, READ, RISK, budget=0, active="execute")
    assert exhausted.propose(BACK).rejected[0].reason == "BUDGET_EXHAUSTED"
    assert exhausted.next().reason == "BUDGET_EXHAUSTED"


def test_an_incomplete_outcome_and_report_format_grant_no_credit():
    state = view(DESIGN, active="execute")
    incomplete = state.finish("Needs another reader", status="needs_decision")
    result = view(DESIGN, incomplete, active=None).propose(BRIEF)
    assert result.facts_only and result.events[0].status == "facts_only"
    current = view(DESIGN, incomplete, *result.events, active=None)
    assert current.facts_only and current.next().stage == "execute"
    assert current.statuses["execute"] == "needs_decision" and current.statuses["report"] == "pending"
    assert current.start().status == "resumed" and current.start().ref is None
    with pytest.raises(ValueError):
        Proposal(stage="design", check=None, action="resumed")


def test_completion_uses_real_evidence_and_unavailable_material_cannot_mean_no_goal():
    assert view(READ, active="execute").finish("Checked", ref="f").ref == "f"
    assert view(active="design", no_target=True, required=()).finish("No applicable goal").status == "completed"
    for facts, code in (
        ({"sources_ready": False, "no_target": True}, "MATERIAL_UNAVAILABLE"),
        ({"unread_changes": ("patch",)}, "MATERIAL_UNAVAILABLE"),
        ({}, "NO_CHECKS"),
    ):
        with pytest.raises(RuntimeFailure) as error:
            view(active="design", required=(), **facts).finish("Checked")
        assert error.value.code == code


def test_exploratory_question_returns_to_work_and_an_unresolved_gap_gets_one_design_retry():
    question = RISK.model_copy(update={"stage": "explore"})
    state = view(DESIGN, READ, question)
    completed = state.finish("Probe raised a question", ref="q")
    assert view(DESIGN, READ, question, completed, active=None).next().stage == "execute"
    skipped = view(DESIGN, READ).propose(SKIP).events[0]
    state = view(DESIGN, READ, skipped, active=None, design_gaps=("gap",))
    retry = state.start()
    assert (retry.stage, retry.status, retry.ref) == ("design", "resumed", None)
    assert view(DESIGN, READ, skipped, retry, active=None, design_gaps=("gap",)).next().stage == "audit"
