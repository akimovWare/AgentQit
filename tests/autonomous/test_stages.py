"""One host journal, replayed through the public SDK without performing work."""

from pathlib import Path
from runpy import run_path

import pytest
from pydantic import ValidationError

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
    result = state.advance((wrong, RETURN, RETURN))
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
    assert resumed.advance((RETURN,)).rejected[0].reason == "FRESH_BASIS_REQUIRED"


def test_current_turn_question_blocks_omission_but_cannot_justify_a_return_yet():
    state = project((DESIGN, READ, RISK), revision="v1", budget=2, work=WORK.model_copy(update={"turn": 2}))
    assert state.bases("design", "A") == ("f",)
    skip = Proposal(stage="explore", action="skip", check=None, reason="Only one reader")
    assert state.advance((skip,)).rejected[0].reason == "EXPLORATION_NOT_READY"
    ready = project((DESIGN, READ), revision="v1", budget=1, work=WORK)
    assert ready.advance((skip,)).events[0].status == "skipped"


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
    result = state.advance((COMPLETE, SKIP, SKIP))
    assert result.accepted == (COMPLETE, SKIP)
    assert result.rejected == (Refusal(proposal=SKIP, reason="DUPLICATE_PROPOSAL"),)
    assert [(e.stage, e.status) for e in result.events] == [
        ("execute", "completed"),
        ("explore", "skipped"),
        ("audit", "active"),
    ]
    resumed = view(DESIGN, READ, *result.events, active=None)
    assert resumed.next().stage == "audit"
    assert resumed.advance((SKIP,)).rejected[0].reason == "SKIP_NOT_AVAILABLE"
    assert resumed.advance((Proposal(stage="audit", check=None, action="skip"),)).rejected


def test_return_takes_priority_over_choices_without_erasing_earlier_refusals():
    state = view(CRITERIA, READ, active="execute")
    invalid = SKIP.model_copy(update={"reason": " "})
    back = BACK.model_copy(update={"ref": "f"})
    result = state.advance((invalid, COMPLETE, BRIEF, SKIP, back, COMPLETE))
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
    result = state.advance((COMPLETE, SKIP, BACK))
    assert result.accepted == (BACK,)
    assert result.priority.stage == "criteria"
    assert [r.reason for r in result.rejected] == ["OPEN_OBLIGATIONS", "EXPLORATION_NOT_READY"]
    exhausted = view(CRITERIA, READ, RISK, budget=0, active="execute")
    assert exhausted.advance((BACK,)).rejected[0].reason == "BUDGET_EXHAUSTED"
    assert exhausted.next().reason == "BUDGET_EXHAUSTED"


def test_an_incomplete_outcome_and_report_format_grant_no_credit():
    state = view(DESIGN, active="execute")
    incomplete = state.finish("Needs another reader", status="needs_decision")
    result = view(DESIGN, incomplete, active=None).advance((BRIEF,))
    assert result.facts_only and result.events[0].status == "facts_only"
    current = view(DESIGN, incomplete, *result.events, active=None)
    assert current.facts_only and current.next().stage == "execute"
    assert incomplete.status == "needs_decision" and current.statuses["report"] == "pending"
    assert result.events[-1].status == "resumed" and result.events[-1].ref is None
    assert current.start() is None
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
    skipped = view(DESIGN, READ).advance((SKIP,)).events[0]
    state = view(DESIGN, READ, skipped, active=None, design_gaps=("gap",))
    retry = state.start()
    assert (retry.stage, retry.status, retry.ref) == ("design", "resumed", None)
    assert view(DESIGN, READ, skipped, retry, active=None, design_gaps=("gap",)).next().stage == "audit"


def test_offline_example_replays_the_report_and_keeps_mandatory_audit():
    demo = run_path(str(Path(__file__).parents[2] / "examples/autonomous/stage_decisions.py"))
    events = demo["run"]()
    assert [e.order for e in events] == list(range(1, len(events) + 1))
    assert [(e.stage, e.status) for e in events if isinstance(e, StageEvent)][-3:] == [
        ("audit", "active"),
        ("audit", "completed"),
        ("report", "active"),
    ]


def test_replay_rejects_missing_versions_unknown_receipts_and_disordered_turns():
    for event in (DESIGN, READ):
        with pytest.raises(ValidationError):
            type(event).model_validate(event.model_dump(exclude={"revision"}))
    claim = StageEvent(
        stage="design",
        status="reopened",
        revision="v1",
        order=4,
        turn=3,
        reason="Read another source",
        check="A",
        ref="q",
    )
    for history in (
        (DESIGN, claim),
        (DESIGN, RISK.model_copy(update={"revision": "old"}), claim),
        (RISK, claim),
        (DESIGN, RISK, claim.model_copy(update={"check": None})),
        (DESIGN, RISK, claim.model_copy(update={"turn": 2})),
        (DESIGN, RISK, RISK.model_copy(update={"order": 4})),
        (READ, DESIGN),
        (DESIGN, READ.model_copy(update={"turn": 0})),
        (DESIGN, READ.model_copy(update={"turn": 4})),
        (DESIGN, READ.model_copy(update={"order": 1})),
    ):
        with pytest.raises(RuntimeFailure):
            view(*history)


def test_same_reference_can_be_used_once_for_each_visited_stage_only():
    criteria = CRITERIA.model_copy(update={"order": 2})
    journal = (DESIGN, criteria, RISK)
    state = view(*journal)
    first = state.advance((RETURN,))
    after = view(*journal, *first.events)
    assert not after.bases("design", "A") and after.bases("criteria", "A") == ("q",)
    second = after.advance((BACK,))
    assert second.priority.stage == "criteria"
    resumed = view(*journal, *first.events, *second.events)
    assert not resumed.bases("criteria", "A") and not resumed.bases("design", "A")
    assert resumed.advance((RETURN,)).rejected[0].reason == "FRESH_BASIS_REQUIRED"


def test_planner_cannot_set_status_budget_revision_or_eligibility():
    for extra in ({"status": "resumed"}, {"budget": 1}, {"revision": "v1"}, {"eligible": True}):
        with pytest.raises(ValidationError):
            Proposal(**(RETURN.model_dump() | extra))
    with pytest.raises(ValidationError):
        Proposal.model_validate_json('{"stage":"design","stage":"execute","check":"A"}')
    assert view(READ, active="execute").advance((Proposal(stage="audit", check=None, action="complete"),)).rejected


def test_source_and_criteria_gaps_precede_execution():
    assert view(READ, sources_ready=False).next().stage == "sources"
    unread = view(READ, unread_changes=("edit",))
    assert unread.next().stage == "sources" and unread.next().targets == ("edit",)
    assert view(READ, criteria_ready=False).next().stage == "criteria"

    history = READ, unread.start()
    design = view(*history, active=None, design_ready=False, required=("A", "B")).advance()
    assert [(e.stage, e.status) for e in design.events] == [("sources", "completed"), ("design", "active")]
    history += tuple(StageEvent.model_validate_json(e.model_dump_json()) for e in design.events)
    execution = view(*history, active=None, required=("A", "B")).advance()
    assert [(e.stage, e.status) for e in execution.events] == [("design", "completed"), ("execute", "active")]
    assert execution.next.targets == ("B",)
    assert not view(*history, *execution.events, active=None, required=("A", "B")).advance().events


def test_only_confirmed_absence_of_a_goal_permits_omitting_design_and_execution():
    proposals = [SKIP.model_copy(update={"stage": stage}) for stage in ("design", "execute")]
    empty = view(active="criteria", required=(), no_target=True)
    assert empty.advance(proposals).accepted == tuple(proposals)
    for facts in ({"no_target": False}, {"no_target": True, "sources_ready": False}):
        assert not view(required=(), **facts).advance(proposals).accepted
    assert not view(no_target=True).advance(proposals).accepted


def test_audit_summary_is_optional_but_independent_review_is_mandatory():
    brief = BRIEF.model_copy(update={"stage": "audit"})
    result = view(READ, active="execute").advance((SKIP, brief, brief))
    assert result.accepted == (SKIP, brief)
    assert result.facts_only == {"audit"}
    assert result.rejected == (Refusal(proposal=brief, reason="DUPLICATE_PROPOSAL"),)
    pending = view(READ, *result.events, active=None)
    assert pending.next().stage == "audit" and pending.statuses["audit"] == "active"
    assert pending.facts_only == {"audit"}
    assert pending.advance((Proposal(stage="audit", check=None, action="complete"),)).rejected
    assert view(active="execute").advance((brief,)).rejected


def test_new_verification_after_an_objection_permits_another_skip_and_requires_review():
    first = view(READ, active="execute").advance((SKIP,))
    reviewed = StageEvent(stage="audit", status="completed", revision="v1", turn=3, order=6, reason="Checked")
    resumed = StageEvent(stage="execute", status="resumed", revision="v1", turn=4, order=7, reason="Check again")
    receipt = READ.model_copy(update={"order": 8, "turn": 4, "ref": "new"})
    history = READ.model_copy(update={"eligible": False}), *first.events, reviewed, resumed, receipt
    state = view(*history, turn=4, active="execute", audit_ready=True)
    again = state.advance((SKIP,))
    assert again.accepted == (SKIP,)
    assert view(*history, *again.events, turn=4, active=None, audit_ready=True).next().stage == "audit"


def test_final_turn_may_record_completion_without_authorizing_another_call():
    state = view(DESIGN, READ, budget=0, active="execute")
    result = state.advance((COMPLETE, SKIP, RETURN.model_copy(update={"ref": "f"})))
    assert result.accepted == (COMPLETE, SKIP)
    assert result.rejected[0].reason == "BUDGET_EXHAUSTED"
    assert state.statuses["execute"] == "active"
    assert state.finish("Verified").status == "completed"


def test_an_open_question_defers_the_summary_choice():
    for ready in (True, False):
        assert view(READ, RISK, sources_ready=ready).advance((BRIEF,)).rejected[0].reason == "OPEN_OBLIGATIONS"
    assert view(READ, RISK.model_copy(update={"eligible": False})).advance((BRIEF,)).facts_only == {"report"}


def test_inconclusive_exploration_yields_one_non_credit_outcome():
    complete = COMPLETE.model_copy(update={"stage": "explore"})
    result = view(READ).advance((complete,))
    assert [e.status for e in result.events if e.stage == "explore"] == ["needs_decision"]
    gap = Proposal(stage="explore", action="needs_decision", check=None, reason="Reader unavailable")
    outcome = view(READ).advance((gap,))
    assert outcome.accepted == (gap,)
    assert outcome.events[0].reason == gap.reason and outcome.events[0].status == "needs_decision"


def test_clarifying_text_reuses_the_receipt_but_a_challenged_observation_cannot():
    closed = view(READ, active="execute").advance((COMPLETE, SKIP))
    assert closed.events[-1].stage == "audit"
    history = READ, *closed.events
    clarify = view(*history, active="audit", pending_actions=("clarify",)).start()
    assert clarify.stage == "execute" and clarify.status == "resumed" and not clarify.ref
    corrected = view(*history, clarify, active=None).advance((COMPLETE, SKIP))
    assert corrected.accepted == (COMPLETE, SKIP)
    assert view(*history, clarify, *corrected.events, active=None).next().stage == "audit"
    contested = READ.model_copy(update={"eligible": False})
    assert not view(contested, *history[1:], clarify, active=None).advance((SKIP,)).accepted


def test_expired_only_receipt_after_resuming_leaves_the_target_open():
    finished = view(READ, active="execute").advance((COMPLETE, SKIP))
    resumed = StageEvent(
        stage="execute", status="resumed", order=6, turn=4, revision="v1", reason="Clarify the coverage claim"
    )
    expired = READ.model_copy(update={"eligible": False})
    state = view(expired, *finished.events, resumed, turn=4, active=None)
    assert (state.next().stage, state.next().targets) == ("execute", ("A",))
    result = state.advance((SKIP, COMPLETE))
    assert not result.events
    assert [r.reason for r in result.rejected] == ["EXPLORATION_NOT_READY", "OPEN_OBLIGATIONS"]
    exploration = view(expired, active="explore")
    assert exploration.finish("No current observation").status == "needs_decision"
    assert not exploration.advance((SKIP,)).accepted


def test_planning_and_advancing_a_partial_plan_keeps_only_the_missing_check():
    state = view(active=None, required=("A", "B"))
    plan = state.plan()
    assert [event.stage for event in plan.events] == ["sources", "criteria", "design"]
    started = view(*plan.events, active=None, required=("A", "B")).advance()
    assert started.next.stage == "execute"
    receipt = READ.model_copy(update={"order": len(plan.events) + len(started.events) + 1, "turn": 4})
    state = view(*plan.events, *started.events, receipt, active=None, turn=4, required=("A", "B"))
    partial = state.advance((SKIP,), finish=True)
    assert not partial.events and not partial.review_required
    assert (partial.next.stage, partial.next.targets) == ("execute", ("B",))
    unread = view(active=None, unread_changes=("edit",))
    assert "sources" not in {e.stage for e in unread.plan().events}


def test_planning_without_a_target_and_execution_without_a_plan_need_review():
    empty = view(active=None, required=(), no_target=True, has_plan=False)
    omit = [SKIP.model_copy(update={"stage": stage}) for stage in ("design", "execute")]
    turn = empty.advance(omit, finish=True)
    assert [e.stage for e in turn.events if e.status == "skipped"] == ["design", "execute"]
    assert turn.review_required and turn.next.stage == "audit" and not turn.next.targets
    state = view(active="execute", required=(), has_plan=False)
    separate = state.advance()
    assert separate.next.stage == "audit" and not separate.next.targets
    assert not separate.review_required
    assert separate.events[0].status == "needs_decision"


def test_exploratory_question_and_reply_resume_both_stages_before_audit():
    state = view(READ, active="execute")
    first = state.advance()
    assert first.next.stage == "explore"
    question = RISK.model_copy(update={"order": 5, "turn": 4, "stage": "explore"})
    state = view(READ, *first.events, question, turn=4, active=None)
    followup = state.advance()
    assert followup.events[0].ref == "q" and "question" in followup.events[0].reason
    assert (followup.next.stage, followup.events[-1].status) == ("execute", "resumed")
    closed = question.model_copy(update={"eligible": False})
    history = READ, *first.events, closed, *followup.events
    state = view(*history, turn=5, active=None)
    probe = state.advance()
    assert (probe.next.stage, probe.events[-1].status) == ("explore", "resumed")
    state = view(*history, *probe.events, turn=6, active=None)
    end = state.advance(finish=True)
    assert end.events[0].status == "needs_decision" and end.events[0].reason == "NOT_VERIFIED"
    assert end.review_required and end.next.stage == "audit"


def test_execution_questions_do_not_block_verified_planning_material():
    other = RISK.model_copy(update={"order": 4, "ref": "q2", "check": "B"})
    state = view(RISK, other, active=None, required=("A", "B"))
    plan = state.plan()
    assert [e.stage for e in plan.events] == ["sources", "criteria", "design"]
    assert view(RISK, other, *plan.events, active=None, required=("A", "B")).next().stage == "execute"


def test_an_empty_exploration_stays_open_until_an_explicit_finish():
    state = view(READ, active="explore")
    pending = state.advance()
    assert not pending.events and pending.next.stage == "explore" and not pending.review_required
    finish = state.advance(finish=True)
    assert finish.events[0].status == "needs_decision" and finish.review_required


def test_planning_preserves_ready_material_while_changes_are_unread():
    state = view(active=None, unread_changes=("edit",))
    skip = SKIP.model_copy(update={"stage": "criteria"})
    plan = state.plan((skip,))
    assert plan.accepted == (skip,)
    assert [(e.stage, e.status) for e in plan.events] == [("criteria", "skipped"), ("design", "completed")]
    assert view(*plan.events, active=None, unread_changes=("edit",)).next().stage == "sources"


def test_execution_closes_before_implicit_transition_or_accepted_skip():
    state = view(READ, active="execute")
    result = state.advance((SKIP,), finish=True)
    assert [e.stage for e in result.events] == ["execute", "explore", "audit"]


def test_active_exploration_with_work_in_flight_waits_for_its_result():
    state = view(READ, active="explore", pending_actions=("read",))
    turn = state.advance()
    assert turn.next.stage == "explore" and not turn.events


@pytest.mark.parametrize("visited", [DESIGN, CRITERIA])
def test_a_processed_return_does_not_repeat_the_same_request(visited):
    initial = view(visited, READ)
    request = RETURN.model_copy(update={"ref": "f", "stage": visited.stage})
    returned = initial.advance((request,))
    resumed = view(visited, READ, *returned.events, active=None, turn=4)
    turn = resumed.advance()
    assert turn.events[0].stage == visited.stage and turn.events[0].status == "completed"
    assert turn.next.stage == "explore"


def test_unavailable_checks_are_neither_evidence_nor_future_work():
    state = view(READ, required=("A", "B"), blocked=("B",), active="execute")
    turn = state.advance((SKIP,), finish=True)
    assert turn.events[0].status == "needs_decision"
    assert turn.next.stage == "explore" and not turn.review_required
    partial = view(READ, required=("A", "B", "C"), blocked=("B",), active="execute")
    assert partial.next().targets == ("C",)


def test_only_proposals_cross_the_planner_boundary_and_are_always_rechecked():
    valid = view(READ, active="execute")
    result = valid.advance((COMPLETE, SKIP))
    assert result.accepted == (COMPLETE, SKIP)
    missing = view(READ.model_copy(update={"role": "finding"}), active="execute")
    for foreign in (
        result,
        result.events,
        result.model_copy(update={"events": ()}),
        type(result).model_validate_json(result.model_dump_json()),
        valid.plan(),
        result.model_dump(),
    ):
        with pytest.raises(RuntimeFailure) as error:
            missing.advance(foreign, finish=True)
        assert error.value.code == "INVALID_PROPOSAL"
    replay = missing.advance(result.accepted)
    assert not replay.accepted and len(replay.rejected) == 2
    assert not any(e.status in {"completed", "skipped"} for e in replay.events)


def test_explicit_and_implicit_planning_use_the_same_verified_facts_during_an_action():
    state = view(active=None, pending_actions=("read",))
    design = COMPLETE.model_copy(update={"stage": "design"})
    explicit = state.plan((design,))
    assert explicit.accepted == (design,)
    assert [e.status for e in explicit.events] == [e.status for e in state.plan().events] == ["completed"] * 3


@pytest.mark.parametrize("facts", [{"blocked": ("A",)}, {"no_target": True, "required": ()}])
def test_a_plan_still_requires_an_exploration_decision_without_a_verification(facts):
    state = view(active="execute", has_plan=True, **facts)
    turn = state.advance(finish=True)
    assert turn.next.stage == "explore" and not turn.review_required
    probe = view(*turn.events, active=None, **facts)
    done = probe.advance(finish=True)
    assert done.events[0].status == "needs_decision" and done.review_required


def test_new_question_outranks_an_action_but_an_old_discovery_cannot_be_reused():
    risk = RISK.model_copy(update={"stage": "explore"})
    state = view(READ, risk, active="explore", pending_actions=("read",))
    turn = state.advance()
    assert turn.next.stage == "execute" and turn.events[0].ref == risk.ref
    resumed = StageEvent(stage="explore", status="resumed", order=6, turn=4, revision="v1", reason="Try again")
    probe = view(READ, risk, resumed, active=None, turn=4, pending_actions=("read",))
    waiting = probe.advance()
    assert waiting.next.stage == "explore" and not waiting.events


def test_no_plan_audit_response_can_request_review_without_any_reads():
    state = view(active="execute", required=(), has_plan=False)
    first = state.advance()
    audit = view(*first.events, active=None, required=(), has_plan=False)
    final = audit.advance(finish=True, classify=True)
    assert final.review_required and final.next.stage == "audit" and not final.next.targets


def test_summary_survives_priority_and_a_duplicate_return_keeps_its_refusal_on_replay():
    state = view(DESIGN, READ, active="execute")
    request = RETURN.model_copy(update={"ref": "f"})
    decisions = state.advance((COMPLETE, BRIEF, request, request))
    assert decisions.accepted == (BRIEF, request)
    assert [r.reason for r in decisions.rejected] == ["SUPERSEDED_BY_REVISIT", "DUPLICATE_PROPOSAL"]
    replayed = view(DESIGN, READ.model_copy(update={"eligible": False}), *decisions.events, active=None)
    assert replayed.statuses["design"] == "reopened" and replayed.facts_only == {"report"}
    assert not replayed.bases("design", "A")


def test_unavailable_source_is_an_explicit_gap_but_a_pending_read_stays_open():
    unavailable = view(sources_ready=False, active=None)
    plan = unavailable.plan()
    assert (plan.events[0].stage, plan.events[0].status) == ("sources", "needs_decision")
    assert plan.events[0].reason == "MATERIAL_UNAVAILABLE"
    resumed = view(*plan.events, sources_ready=False, active=None)
    assert not resumed.plan().events
    unread = view(sources_ready=False, unread_changes=("edit",), active=None)
    assert "sources" not in {e.stage for e in unread.plan().events}


@pytest.mark.parametrize("classify", [False, True])
def test_a_response_on_the_coverage_step_does_not_repeat_the_same_request(classify):
    audit = view(active="audit", has_plan=False, required=())
    outcome = audit.advance(classify=classify)
    assert outcome.next.stage == "report" and not outcome.next.targets
    assert not outcome.review_required
    assert outcome.next.reason != "All mandatory checks have conclusive evidence"


def test_an_acknowledged_constraint_cannot_be_fixed_by_changing_the_plan():
    state = view(active="execute", required=("A",), blocked=("A",), design_gaps=("A",), design_ready=False)
    assert state.advance().next.stage == "explore"
    actionable = view(active="execute", required=("A",), blocked=("A",), design_gaps=("A", "B"))
    assert actionable.next().targets == ("B",)


def test_a_read_can_reopen_an_older_question_without_moving_its_boundary():
    entered = StageEvent(stage="explore", status="active", revision="v1", turn=3, order=4, reason="Probe")
    receipt = Observation(
        kind="fact", ref="r", check="A", stage="explore", revision="v1", turn=3, order=5, eligible=True, role="finding"
    )
    earlier = RISK.model_copy(update={"stage": "execute"})
    started = DESIGN.model_copy(update={"stage": "execute", "status": "active"})
    history = started, READ, earlier, entered, receipt
    state = view(*history, pending_actions=("read",))
    assert state.bases("explore", "A") == ("r",)
    turn = state.advance()
    assert turn.next.stage == "execute"
    assert turn.events[0].ref == "q"
    closed = earlier.model_copy(update={"eligible": False})
    state = view(started, READ, closed, entered, receipt, *turn.events, active=None, turn=4)
    back = state.advance()
    assert back.next.stage == "explore" and back.events[-1].status == "resumed"
    final = view(started, READ, closed, entered, receipt, *turn.events, *back.events, active=None, turn=5)
    assert final.advance(finish=True).events[0].status == "needs_decision"

    unrelated = view(READ, earlier, entered, receipt.model_copy(update={"check": "B"}), pending_actions=("read",))
    assert unrelated.advance().next.stage == "explore"


@pytest.mark.parametrize("check", ["A", "B"])
def test_selected_check_is_the_only_execution_target_on_both_sides_of_replay(check):
    state = view(active=None, required=("A", "B"))
    choice = Proposal(stage="execute", check=check)
    turn = state.advance((choice,))
    assert turn.accepted == (choice,)
    assert turn.next.targets == (check,)
    saved = [StageEvent.model_validate_json(e.model_dump_json()) for e in turn.events]
    resumed = view(*saved, active=None, required=("A", "B"))
    assert resumed.next().targets == (check,)
    assert resumed.advance().next.targets == (check,)
    assert not state.advance((Proposal(stage="execute", check="unknown"),)).next.targets


def test_known_blockers_do_not_force_design_for_a_separate_unverified_target():
    state = view(READ, required=("A", "B", "C"), blocked=("B",), active="execute", design_ready=False)
    assert state.next().stage == "execute" and state.next().targets == ("C",)
    state = view(READ, required=("A", "B", "C"), blocked=("B", "C"), active="execute", design_ready=False)
    assert state.next().stage == "explore"


def test_an_unverified_claim_after_a_read_only_audit_requires_independent_review():
    claim = READ.model_copy(update={"role": "finding"})
    state = view(claim, has_plan=False, required=(), active="audit")
    for classify in (False, True):
        turn = state.advance(finish=False, classify=classify)
        assert not turn.next.targets and turn.review_required


def test_design_precedes_the_first_read_and_a_partial_result_keeps_its_design_gap():
    facts = dict(active="execute", required=("A", "B"), blocked=("A",), design_gaps=("B",), design_ready=False)
    initial = view(**facts)
    assert initial.next().stage == "design"
    partial = DESIGN.model_copy(update={"status": "needs_decision", "turn": 0})
    started = DESIGN.model_copy(update={"stage": "execute", "status": "active", "order": 2})
    state = view(partial, started, **facts)
    assert state.next().targets == ("B",) and state.next().stage == "execute"
    receipt = READ.model_copy(update={"order": 3, "check": None, "verifies": ("B",)})
    state = view(partial, started, receipt, **facts)
    probe = state.advance(finish=True)
    assert not probe.review_required and probe.next.stage == "explore"
    state = view(partial, started, receipt, *probe.events, **facts)
    revisit = state.advance(finish=True)
    assert not revisit.review_required and revisit.next.stage == "design" and revisit.next.targets == ("B",)


def test_open_clarification_precedes_independent_review():
    claim = READ.model_copy(update={"role": "finding", "check": None})
    question = RISK.model_copy(update={"check": None, "stage": "audit"})
    state = view(claim, question, active="audit", has_plan=False, design_ready=False, required=())
    turn = state.advance()
    assert turn.next.stage == "execute" and not turn.review_required


def test_missing_material_decision_is_recorded_once_on_an_active_source_step():
    start = DESIGN.model_copy(update={"stage": "sources", "status": "active", "turn": 0})
    state = view(start, active="sources", sources_ready=False, criteria_ready=False, design_ready=False)
    turn = state.advance()
    assert [(e.stage, e.status) for e in turn.events] == [("sources", "needs_decision")]
    assert not turn.review_required


def test_a_final_unplanned_finding_always_reaches_review_without_a_new_read():
    start = DESIGN.model_copy(update={"stage": "execute", "status": "active"})
    closed = RISK.model_copy(update={"check": None, "eligible": False, "order": 2, "turn": 1})
    claim = READ.model_copy(update={"role": "finding", "check": None, "order": 3})
    state = view(start, closed, claim, budget=0, active="execute", has_plan=False, required=(), design_ready=False)
    turn = state.advance(classify=True)
    assert turn.review_required and turn.next.stage == "audit" and not turn.next.targets


def test_requested_reread_requires_a_new_receipt_without_withdrawing_an_independent_check():
    receipt = READ.model_copy(update={"order": 1, "turn": 1, "verifies": ("A", "B")})
    done = StageEvent(stage="execute", status="completed", order=2, turn=1, revision="v1", reason="Both checked")
    detail = READ.model_copy(update={"order": 3, "ref": "detail", "role": "context"})
    history = receipt, done, detail
    state = view(*history, active=None, required=("A", "B"))
    request = Proposal(stage="execute", check="A", action="revisit", ref="detail")
    returned = state.advance((request,))
    assert returned.next.targets == ("A",)
    history += returned.events
    pending = view(*history, active=None, required=("A", "B"))
    assert not pending.advance((COMPLETE,)).accepted
    assert not pending.advance((SKIP,)).accepted
    assert pending.next().targets == ("A",)
    with pytest.raises(RuntimeFailure) as error:
        pending.finish("Use the previous receipt")
    assert error.value.code == "OPEN_OBLIGATIONS"
    assert pending.advance().next.targets == ("A",)
    assert pending.progress.passed == ("B",)
    fresh = READ.model_copy(update={"order": 5, "turn": 4, "ref": "again"})
    after = view(*history, fresh, active=None, turn=4, required=("A", "B"))
    assert after.next().stage == "explore" and after.progress.passed == ("A", "B")


@pytest.mark.parametrize("skip", [False, True])
def test_last_classification_records_exploration_limit_before_review_unless_justifiably_skipped(skip):
    state = view(READ, active="execute", has_plan=True, budget=0)
    turn = state.advance((SKIP,) if skip else (), finish=True, classify=True)
    assert not turn.rejected
    assert [(e.stage, e.status) for e in turn.events] == [
        ("execute", "completed"),
        ("explore", "skipped" if skip else "needs_decision"),
        ("audit", "active"),
    ]
    assert turn.review_required and turn.next.stage == "audit" and not turn.next.targets
    resumed = view(READ, *turn.events, active=None, budget=0)
    assert resumed.statuses["explore"] == ("skipped" if skip else "needs_decision")
    assert not resumed.advance(finish=True, classify=True).events


def test_last_response_preserves_a_current_exploration_and_does_not_close_missing_checks():
    done = StageEvent(
        stage="explore", status="completed", ref="f", revision="v1", order=3, turn=2, reason="Read the second counter"
    )
    state = view(READ.model_copy(update={"stage": "explore"}), done, active=None, budget=0)
    final = state.advance(finish=True, classify=True)
    assert final.review_required and [e.stage for e in final.events] == ["audit"]
    missing = view(active="execute", budget=0)
    assert not missing.advance(finish=True, classify=True).review_required


def test_planner_visibility_cannot_withdraw_or_grant_verified_coverage():
    receipt = READ.model_copy(update={"verifies": ("A", "B")})
    options = dict(required=("A", "B"), active="execute")
    hidden = view(DESIGN, receipt, visible_refs=(), **options)
    assert hidden.progress.passed == ("A", "B") and hidden.next().stage == "explore"
    assert not hidden.bases("design", "A")
    request = RETURN.model_copy(update={"ref": "f"})
    assert hidden.advance((request,)).rejected[0].reason == "FRESH_BASIS_REQUIRED"
    assert hidden.finish("Both verified", ref="f").ref == "f"
    general = READ.model_copy(update={"order": 3, "ref": "all", "role": "context", "check": None})
    history = DESIGN, receipt, general
    visible = view(*history, visible_refs=("f",), **options)
    assert visible.bases("design", "A") == ("f",) and not visible.bases("design", "B")
    assert not visible.bases("design", None)
    saved = (type(e).model_validate_json(e.model_dump_json()) for e in (*history, *visible.advance().events))
    resumed = view(*saved, active=None, required=("A", "B"), visible_refs=("all",))
    assert resumed.progress.passed == ("A", "B") and not resumed.bases("design", "A")
    assert resumed.bases("design", None) == ("all",)
    broad = request.model_copy(update={"ref": "all", "check": None})
    assert resumed.advance((request, broad)).outcomes == (
        Refusal(proposal=request, reason="FRESH_BASIS_REQUIRED"),
        broad,
    )
    stale = view(DESIGN, receipt.model_copy(update={"eligible": False}), visible_refs=("f",), **options)
    assert stale.next().targets == ("A", "B") and not stale.bases("design", "A")


def test_a_stage_wide_basis_cannot_authorize_an_unnamed_execution_return():
    execution = DESIGN.model_copy(update={"stage": "execute"})
    general = READ.model_copy(update={"check": None, "role": "context"})
    state = view(execution, general, required=("A", "B"))
    for action in ("revisit", "select"):
        denied = state.advance((Proposal(stage="execute", check=None, ref="f", action=action),))
        assert not denied.accepted and not denied.next.targets
        assert all(e.status == "resumed" and not e.ref and not e.check for e in denied.events)
        assert denied.rejected[0].reason == "EXECUTION_TARGET_REQUIRED"
    with pytest.raises(ValidationError):
        StageEvent(stage="execute", status="reopened", revision="v1", order=3, turn=3, reason="Repeat", ref="f")


def test_review_with_unavailable_material_preserves_the_limitation_for_reporting():
    first = view(active="sources", sources_ready=False, turn=1)
    gap = first.plan().events[0]
    review = StageEvent(stage="audit", status="active", revision="v1", order=2, turn=2, reason="Review the gap")
    pending = view(gap, review, active="audit", sources_ready=False)
    with pytest.raises(RuntimeFailure):
        pending.finish("Not reviewed")
    state = view(gap, review, active="audit", sources_ready=False, audit_ready=True)
    outcome = state.finish("Reviewed the available evidence")
    assert outcome.status == "needs_decision" and "unavailable" in outcome.reason.lower()
    saved = StageEvent.model_validate_json(outcome.model_dump_json())
    report = view(gap, review, saved, active=None, sources_ready=False, audit_ready=True)
    assert report.next().stage == "report" and report.next().reason == outcome.reason


@pytest.mark.parametrize("pending", [(), ("read",)])
def test_last_verified_change_closes_material_once_before_execution(pending):
    entered = StageEvent(stage="sources", status="active", revision="v1", order=1, turn=1, reason="Inspect changes")
    before = view(entered, active="sources", unread_changes=("edit",))
    assert before.advance().events == ()
    change = Observation(
        kind="fact", ref="edit", stage="sources", check=None, revision="v1", order=2, turn=3, eligible=True
    )
    state = view(entered, change, active="sources", pending_actions=pending)
    result = state.advance()
    assert [(e.stage, e.status) for e in result.events] == [("sources", "completed"), ("execute", "active")]
    assert result.next.stage == "execute"
    resumed = view(entered, change, *result.events, active="execute")
    assert not any(e.stage == "sources" for e in resumed.advance().events)
    missing = view(entered, change, active="sources", sources_ready=False)
    assert [(e.stage, e.status) for e in missing.advance().events] == [("sources", "needs_decision")]


@pytest.mark.parametrize("check,code", [("A", "FRESH_BASIS_REQUIRED"), (None, "EXECUTION_TARGET_REQUIRED")])
def test_refused_return_still_records_the_host_transition_without_read_grants(check, code):
    state = view(READ, active="execute")
    request = Proposal(stage="execute", check=check, action="revisit", ref="unknown")
    turn = state.advance((request,), finish=True)
    assert turn.rejected == (Refusal(proposal=request, reason=code),) and not turn.accepted
    assert turn.next.stage == "explore" and not turn.next.targets and not turn.review_required
    assert [(e.stage, e.status) for e in turn.events] == [("execute", "completed"), ("explore", "active")]
    assert not turn.events[-1].check and not turn.events[-1].ref
    reloaded = [StageEvent.model_validate_json(e.model_dump_json()) for e in turn.events]
    resumed = view(READ, *reloaded, active=None, turn=4)
    assert resumed.active == resumed.next().stage == "explore"
    assert resumed.start() is None


def test_stale_criteria_basis_records_a_targetless_host_entry_after_execution():
    receipt = READ.model_copy(update={"order": 1, "turn": 1})
    confirmed = CRITERIA.model_copy(update={"order": 2})
    executing = StageEvent(stage="execute", status="active", revision="v1", order=3, turn=1, reason="Observe")
    state = view(receipt, confirmed, executing, active="execute", turn=2, budget=4)
    request = Proposal(stage="criteria", action="revisit", ref="f", check=None)
    turn = state.advance((request,), finish=True)
    assert turn.rejected == (Refusal(proposal=request, reason="FRESH_BASIS_REQUIRED"),)
    assert [(e.stage, e.status) for e in turn.events] == [("execute", "completed"), ("explore", "active")]
    assert not turn.next.targets and not turn.review_required
    assert view(receipt, confirmed, executing, *turn.events, active=None).active == "explore"


def test_planning_cannot_select_or_reopen_execution():
    choice = Proposal(stage="execute", check="A")
    initial = view(active=None)
    plan = initial.plan((choice,))
    assert not plan.accepted and plan.rejected[0].reason == "STEP_NOT_AVAILABLE"
    assert [e.stage for e in plan.events] == ["sources", "criteria", "design"]
    ready = view(*plan.events, active=None)
    assert ready.advance((choice,)).next.targets == ("A",)
    prior = DESIGN.model_copy(update={"stage": "execute"})
    state = view(prior, READ, active=None)
    revisit = Proposal(stage="execute", check="A", ref="f", action="revisit")
    assert not state.plan((revisit,)).accepted
    assert state.advance((revisit,)).priority.targets == ("A",)


def test_pending_reread_refusal_preserves_the_basis_and_other_checks():
    execution = DESIGN.model_copy(update={"stage": "execute"})
    fresh = READ.model_copy(update={"verifies": ("A", "B")})
    journal = execution, fresh
    state = view(*journal, active=None, required=("A", "B"))
    first = state.advance((Proposal(stage="execute", check="A", ref="f"),))
    detail = READ.model_copy(update={"role": "context", "ref": "detail", "order": 4, "turn": 3})
    journal += (*first.events, detail)
    state = view(*journal, active=None, required=("A", "B"))
    refused = state.advance((Proposal(stage="execute", check="A", ref="detail"),))
    assert refused.rejected[0].reason == "RECHECK_PENDING"
    assert not refused.accepted and not refused.events and not refused.next.targets
    assert state.bases("execute", "A") == ("detail",)
    second = detail.model_copy(update={"ref": "second", "order": 5, "check": "B"})
    state = view(*journal, second, active=None, required=("A", "B"))
    both = state.advance((Proposal(stage="execute", check="B", ref="second"),))
    assert both.next.targets == ("B",)
    updated = READ.model_copy(update={"ref": "new", "order": 7, "turn": 4, "check": "B"})
    state = view(*journal, second, *both.events, updated, turn=4, active=None, required=("A", "B"))
    assert state.next().targets == ("A",)


def test_other_revisions_keep_the_journal_position_and_reference_namespace_but_grant_no_credit():
    other = READ.model_copy(update={"revision": "old", "order": 8, "turn": 3})
    state = project(iter((DESIGN, other)), revision="v1", budget=1, work=WORK)
    assert not state.observations and not state.verified
    assert state.next().targets == ("A",)
    assert state.start().order == 9
    for changes, code in (
        ({"order": 8, "turn": 3}, "INVALID_STAGE_HISTORY"),
        ({"order": 9, "turn": 2}, "INVALID_STAGE_HISTORY"),
        ({"order": 9, "turn": 3}, "DUPLICATE_EVIDENCE"),
    ):
        with pytest.raises(RuntimeFailure) as error:
            view(DESIGN, other, READ.model_copy(update=changes))
        assert error.value.code == code


def test_planning_return_preserves_every_outcome_and_replays_only_the_surviving_events():
    state = view(DESIGN, READ, active=None, required=("A", "B"))
    choice = Proposal(stage="execute", check="B")
    confirm = COMPLETE.model_copy(update={"stage": "criteria"})
    back = RETURN.model_copy(update={"ref": "f"})
    plan = state.plan(iter((choice, confirm, BRIEF, back, back, confirm)))
    assert plan.outcomes == (
        Refusal(proposal=choice, reason="STEP_NOT_AVAILABLE"),
        Refusal(proposal=confirm, reason="SUPERSEDED_BY_REVISIT"),
        BRIEF,
        back,
        Refusal(proposal=back, reason="DUPLICATE_PROPOSAL"),
        Refusal(proposal=confirm, reason="REVISIT_PENDING"),
    )
    assert [(e.order, e.stage, e.status) for e in plan.events] == [
        (3, "report", "facts_only"),
        (4, "design", "reopened"),
    ]
    saved = type(plan).model_validate_json(plan.model_dump_json())
    resumed = view(DESIGN, READ, *saved.events, active=None, required=("A", "B"))
    assert resumed.next() == plan.priority and resumed.facts_only == {"report"}
    assert resumed.plan((back,)).rejected == (Refusal(proposal=back, reason="FRESH_BASIS_REQUIRED"),)
    assert resumed.advance().next.targets == ("B",)


@pytest.mark.parametrize(
    ("sample", "changes"),
    [
        (WORK, {"required": ("A", "A")}),
        (WORK, {"blocked": ("B",)}),
        (READ, {"check": None}),
        (RISK, {"role": "verification"}),
        (DESIGN, {"status": "facts_only"}),
        (DESIGN, {"status": "reopened"}),
        (DESIGN, {"status": "resumed", "ref": "f"}),
        (DESIGN, {"reason": " "}),
    ],
)
def test_inconsistent_journal_inputs_are_rejected_before_projection(sample, changes):
    with pytest.raises(ValidationError):
        type(sample).model_validate(sample.model_dump() | changes)


@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        ({"required": (), "no_target": True}, "No applicable test target"),
        ({"required": ("A", "B"), "blocked": ("B",)}, "Report unresolved obligations"),
    ],
)
def test_a_report_preserves_the_reviewed_limitation_and_cannot_close_without_review(facts, reason):
    journal = (READ.model_copy(update={"verifies": ("A", "B")}),) if facts.get("blocked") else ()
    initial = view(*journal, active="execute", **facts)
    assert "B" not in initial.verified
    probe = initial.advance(finish=True)
    journal += probe.events
    review = view(*journal, active=None, **facts).advance(finish=True)
    assert review.review_required and review.next.stage == "audit"
    journal += review.events
    audit = view(*journal, active=None, audit_ready=True, **facts)
    journal += (audit.finish("Reviewed the limitation"),)
    report = view(*journal, active=None, audit_ready=True, **facts).start()
    assert (report.stage, report.reason) == ("report", reason)
    journal += (StageEvent.model_validate_json(report.model_dump_json()),)
    with pytest.raises(RuntimeFailure) as error:
        view(*journal, active=None, **facts).finish("Publish")
    assert error.value.code == "OPEN_OBLIGATIONS"
    assert view(*journal, active=None, audit_ready=True, **facts).finish("Recorded").status == "completed"
