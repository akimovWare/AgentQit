"""Exchange typed decisions with a host that owns positions and verifies evidence."""

import json
from typing import get_args

import pytest
from pydantic import ValidationError

from qa_autonomous.sdk.stages import (
    GapReason,
    Observation,
    Proposal,
    Refusal,
    ReturnReason,
    SkipReason,
    Stage,
    StageEvent,
    Work,
    project,
    skip_reason,
)
from qa_runtime.errors import RuntimeFailure

WORK = Work(turn=3, sources_ready=True, criteria_ready=True, design_ready=True, required=("green", "blue"))
RECEIPT = Observation(
    kind="fact",
    ref="receipt",
    check="green",
    verifies=WORK.required,
    role="verification",
    revision="r1",
    order=1,
    turn=1,
    eligible=True,
)
DONE = StageEvent(stage="execute", status="completed", revision="r1", order=2, turn=1, reason="Verified")


def replay(*history):
    return project(iter(history), revision="r1", budget=2, work=WORK)


def restore(event, order):
    payload = json.loads(json.dumps(event.payload()))
    assert payload == event.model_dump(mode="json", exclude={"order"})
    return StageEvent.from_payload(payload, order=order)


def test_skip_vocabulary_covers_the_stages_and_mismatches_are_ordered_refusals():
    reasons = {
        "sources": "empty_scope",
        "criteria": "already_checked",
        "design": "no_test_target",
        "execute": "no_test_target",
        "explore": "no_extra_risk",
        "audit": "already_checked",
        "report": "ledger_only",
    }
    assert {stage: skip_reason(stage) for stage in get_args(Stage.__value__)} == reasons
    assert set(get_args(SkipReason)) == set(reasons.values())
    for stage, reason in reasons.items():
        assert Proposal.from_reason(stage, reason) == Proposal(stage=stage, action="skip", check=None, reason=reason)
    wrong = Proposal.from_reason("report", "already_checked")
    valid = Proposal.from_reason("report", "ledger_only")
    assert wrong.action == "skip" and wrong.reason is None
    turn = replay(RECEIPT, DONE).advance((wrong, valid, valid))
    assert turn.outcomes == (
        Refusal(proposal=wrong, reason="SKIP_REASON_REQUIRED"),
        valid,
        Refusal(proposal=valid, reason="DUPLICATE_PROPOSAL"),
    )
    assert [(e.stage, e.status) for e in turn.events] == [("report", "facts_only"), ("explore", "active")]
    resumed = replay(RECEIPT, DONE, restore(turn.events[0], 5), restore(turn.events[1], 7))
    assert resumed.facts_only == {"report"} and resumed.statuses["report"] == "pending"
    assert resumed.position == 7 and resumed.next().stage == "explore"


def test_compact_reasons_do_not_override_readiness_or_grant_an_unavailable_skip():
    assert set(get_args(GapReason)) == {"unavailable", "needs_answer", "not_checked"}
    state = project((), revision="r1", budget=1, work=WORK.model_copy(update={"active": "execute"}))
    complete = Proposal.from_reason("execute", "artifacts")
    skip = Proposal.from_reason("sources", "empty_scope")
    assert complete.action == "complete"
    assert [r.reason for r in state.advance((complete, skip)).rejected] == ["OPEN_OBLIGATIONS", "SKIP_NOT_AVAILABLE"]
    for reason in get_args(GapReason):
        gap = Proposal.from_reason("execute", reason)
        event = state.advance((gap,)).events[0]
        assert (event.status, event.reason) == ("needs_decision", reason)
        assert restore(event, event.order) == event
    with pytest.raises(ValueError):
        Proposal.from_reason("execute", "unrecognized")


@pytest.mark.parametrize(
    ("stage", "reason"), [("report", "ledger_only"), ("execute", "artifacts"), ("design", "not_checked")]
)
def test_an_extra_kind_cannot_be_silently_discarded_on_a_non_return(stage, reason):
    assert Proposal.from_reason(stage, reason).ref_kind is None
    for kind in ("fact", "question", "", False):
        with pytest.raises(ValueError):
            Proposal.from_reason(stage, reason, ref_kind=kind)


@pytest.mark.parametrize("extra", [{"check": "green"}, {"ref": "receipt"}])
def test_extra_scope_or_evidence_never_grants_a_skip_or_completion(extra):
    state = project((RECEIPT,), revision="r1", budget=2, work=WORK.model_copy(update={"active": "execute"}))
    skip = Proposal.from_reason("report", "ledger_only", **extra)
    complete = Proposal.from_reason("execute", "artifacts", **extra)
    assert state.advance((skip, complete)).outcomes == (
        Refusal(proposal=skip, reason="SKIP_REASON_REQUIRED"),
        Refusal(proposal=complete, reason="STEP_NOT_AVAILABLE"),
    )


@pytest.mark.parametrize(("kind", "other"), [("fact", "question"), ("question", "fact")])
def test_typed_return_binds_the_actual_observation_across_both_serialization_boundaries(kind, other):
    assert set(get_args(ReturnReason)) == {"new_fact", "new_question"}
    signal = Observation(kind=kind, ref="signal", check="green", revision="r1", order=5, turn=2, eligible=True)
    state = replay(RECEIPT, DONE, signal)
    reason = f"new_{kind}"
    for claimed in (None, other, "unknown"):
        invalid = Proposal.from_reason("execute", reason, signal.ref, check="green", ref_kind=claimed)
        assert invalid.ref is None
        assert state.advance((invalid,)).rejected == (Refusal(proposal=invalid, reason="FRESH_BASIS_REQUIRED"),)
    wrong = Proposal.from_reason("execute", f"new_{other}", signal.ref, check="green", ref_kind=other)
    right = Proposal.from_reason("execute", reason, signal.ref, check="green", ref_kind=kind)
    requests = [Proposal.model_validate_json(p.model_dump_json()) for p in (wrong, right)]
    turn = state.advance(requests)
    assert turn.outcomes == (Refusal(proposal=wrong, reason="FRESH_BASIS_REQUIRED"), right)
    (event,) = turn.events
    restored = restore(event, 8)
    assert (restored.order, restored.turn, restored.ref, restored.ref_kind) == (8, 3, "signal", kind)
    assert restored.reason == reason
    for eligible in (False, True):
        current = signal.model_copy(update={"eligible": eligible})
        resumed = replay(RECEIPT, DONE, current, restored)
        assert resumed.latest["execute"] is restored
        assert resumed.progress.passed == ("blue",) and resumed.rechecks == {"green"}
        assert resumed.next().targets == ("green",)
        assert resumed.advance((right,)).rejected == (Refusal(proposal=right, reason="FRESH_BASIS_REQUIRED"),)
    for changes, code in (
        ({"kind": other}, "FRESH_BASIS_REQUIRED"),
        ({"check": "blue"}, "FRESH_BASIS_REQUIRED"),
        ({"revision": "old"}, "UNKNOWN_EVIDENCE"),
    ):
        with pytest.raises(RuntimeFailure) as error:
            replay(RECEIPT, DONE, signal.model_copy(update=changes), restored)
        assert error.value.code == code
    with pytest.raises(RuntimeFailure) as error:
        replay(RECEIPT, DONE, restored)
    assert error.value.code == "UNKNOWN_EVIDENCE"


@pytest.mark.parametrize(("stage", "reason"), [("audit", "already_checked"), ("report", "ledger_only")])
def test_recorded_host_outcomes_remain_readable_without_authorizing_planner_decisions(stage, reason):
    skipped = StageEvent(stage=stage, status="skipped", reason=reason, revision="r1", order=1, turn=1)
    restored = restore(skipped, 1)
    assert restored == skipped
    signal = Observation(kind="fact", ref="note", check=None, revision="r1", order=2, turn=2, eligible=True)
    request = Proposal.from_reason(stage, "new_fact", "note", ref_kind="fact")
    denied = replay(restored, signal).advance((request,))
    assert denied.rejected == (Refusal(proposal=request, reason="HOST_DECISION_REQUIRED"),)
    reopened = StageEvent(stage=stage, status="reopened", reason="Review", ref="note", revision="r1", order=3, turn=3)
    assert replay(restored, signal, restore(reopened, 3)).latest[stage] == reopened


@pytest.mark.parametrize(("kind", "reason"), [("fact", "new_question"), ("question", "new_fact"), ("fact", "Inspect")])
@pytest.mark.parametrize("action", ["select", "revisit"])
def test_plain_proposal_text_never_claims_an_observation_kind(kind, reason, action):
    signal = Observation(kind=kind, ref="note", check="green", revision="r1", order=3, turn=2, eligible=True)
    plain = Proposal(stage="execute", check="green", action=action, ref="note", reason=reason)
    assert "ref_kind" not in plain.model_dump()
    turn = replay(RECEIPT, DONE, signal).advance((Proposal.model_validate_json(plain.model_dump_json()),))
    assert turn.accepted == (plain,)
    (event,) = turn.events
    assert "ref_kind" not in event.payload()
    assert event.reason == (f"New question note. {reason}" if kind == "question" else reason)
    assert restore(event, event.order) == event


@pytest.mark.parametrize("order", [True, 0, -1, "1", 1.0, None])
def test_payload_position_is_strict_and_exclusively_host_supplied(order):
    with pytest.raises(ValidationError):
        StageEvent.from_payload(DONE.payload(), order=order)
    with pytest.raises(ValueError):
        StageEvent.from_payload(DONE.payload() | {"order": order}, order=4)


@pytest.mark.parametrize(
    "change",
    [
        {"order": 2},
        {"extra": "value"},
        {"turn": True},
        {"revision": ""},
        {"status": "facts_only"},
        {"ref_kind": "question"},
        {"status": "reopened", "check": "green", "ref": "receipt", "ref_kind": "fact"},
    ],
)
def test_stage_payload_rejects_foreign_fields_and_invalid_decisions(change):
    with pytest.raises(ValueError):
        StageEvent.from_payload(DONE.payload() | change, order=2)
