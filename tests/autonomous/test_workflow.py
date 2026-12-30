"""A proposal selects work. Only a verified observation and the host can close it."""

import asyncio
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from runpy import run_path

import pytest
from pydantic import ValidationError

from qa_autonomous.feature.audit import Audit, Evidence, Target
from qa_autonomous.feature.workflow import Basis, Objection, Proposal, Review, Workflow, fresh_bases, fresh_basis
from qa_autonomous.sdk.design import Requirement, Source
from qa_autonomous.sdk.messages import digest
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import RunStore

NOW = "2026-03-16T00:00:10Z"
LATER = "2026-03-16T00:00:15Z"
END = "2026-03-16T00:00:20Z"
RULE = Source(ref="rule", kind="requirement", revision="v1", excerpt="Keep reserved seats.")
PLAN = Audit(
    run="sample",
    revision="v1",
    build="b1",
    pins=(("rule", "v1"),),
    sources=(RULE,),
    criteria=(Requirement(name="hold", source="rule", behavior=RULE.excerpt, priority="high", risk="Double booking"),),
    targets=tuple(
        Target(check=k, criterion="hold", subject=f"seat-{k}", operation="seat.read", binding=digest(k))
        for k in ("A", "B")
    ),
)


def fact(check, ref, **changes):
    values = dict(
        check=check,
        refs=(ref,),
        scope=PLAN.scope(check),
        observed_at=NOW,
        valid_until=END,
        verdict="PASS",
        expected="held",
        actual="held",
        reason="Observed",
    )
    return Evidence(**(values | changes))


READY = PLAN.record(fact("A", "a")).record(fact("B", "b"))
SKIPPED = READY.skip_exploration("Only one reader is exposed.", NOW)
FLOW = Workflow(audit=SKIPPED, budget=8)
F = Basis(kind="fact", ref="F", check="A", revision="v1", order=3, eligible=True)
Q = "Does the other reader agree?"


def resume(flow):
    return Workflow.model_validate_json(flow.model_dump_json())


def proposal(ref, check="A"):
    return Proposal(stage="explore", check=check, ref=ref)


def denied(flow, request, now=NOW):
    with pytest.raises(RuntimeFailure) as error:
        flow.propose(request, now)
    return error.value.code


async def approve(screen):
    return Review(snapshot=digest(screen), decision="approve")


def test_public_selector_is_strict_and_rejects_duplicate_references_in_either_order():
    options = dict(check="A", revision="v1", after=2)
    question = F.model_copy(update={"kind": "question", "ref": "Q", "order": 5})
    assert fresh_bases((question, F), **options) == ("F", "Q")
    assert fresh_basis("F", iter((F, question)), **options)
    for change in (
        {"after": None},
        {"after": 3},
        {"after": 4},
        {"revision": "v2"},
        {"check": "B"},
        {"check": None},
        {"used": ("F",)},
    ):
        assert not fresh_basis("F", (F,), **(options | change))
    for other in ({"order": 1}, {"order": 6}, {"eligible": False}, {"check": "B"}, {"kind": "question"}):
        duplicate = F.model_copy(update=other)
        for events in ((F, duplicate, question), (duplicate, F, question)):
            assert fresh_bases(events, **options) == ("Q",)
            assert not fresh_basis("F", events, **options)
    for closed in (question, F):
        assert not fresh_basis(closed.ref, (closed.model_copy(update={"eligible": False}),), **options)
    general = F.model_copy(update={"check": None})
    assert fresh_basis("F", (general,), check=None, revision="v1", after=2)
    assert not fresh_basis("F", (general,), **options)


def test_typed_return_checks_the_host_kind_without_hiding_duplicate_references():
    duplicate = F.model_copy(update={"kind": "question", "order": 4})
    for history in ((F, duplicate), (duplicate, F)):
        assert not fresh_bases(history, check="A", revision="v1", after=2, kind="fact")
    flow = resume(FLOW.context(F.model_copy(update={"order": 8})))
    wrong = Proposal.from_reason("explore", "new_question", "F", check="A", ref_kind="question")
    assert denied(flow, wrong) == "FRESH_BASIS_REQUIRED"
    right = Proposal.from_reason("explore", "new_fact", "F", check="A", ref_kind="fact")
    updated, step = flow.propose(right, NOW)
    assert step.stage == "explore" and step.targets == ("A",)
    assert denied(resume(updated), right) == "FRESH_BASIS_REQUIRED"


@pytest.mark.parametrize("check", ["A", None])
def test_context_reopens_once_only_and_rejection_does_not_move_the_boundary(check):
    flow = resume(FLOW.context(F.model_copy(update={"check": check, "order": 8})))
    assert flow.bases(check, NOW) == ("F",)
    for invalid in (
        proposal("a", check),
        proposal("unknown", check),
        proposal(None, check),
        proposal("F", "B"),
        proposal("F", "A" if check is None else None),
    ):
        assert denied(flow, invalid) == "FRESH_BASIS_REQUIRED"
    flow, step = flow.propose(proposal("F", check), NOW)
    assert step.stage == "explore" and step.targets == (() if check is None else ("A",))
    assert flow.report(NOW).verdict == "INCONCLUSIVE" and flow.report(NOW).exploration is None
    assert denied(resume(flow), proposal("F", check)) == "FRESH_BASIS_REQUIRED"
    done = flow.update(flow.audit.skip_exploration("No further bound readers.", NOW), NOW)
    assert denied(resume(done), proposal("F", check)) == "FRESH_BASIS_REQUIRED"
    with pytest.raises(RuntimeFailure):
        done.context(F.model_copy(update={"order": 12}))


@pytest.mark.parametrize(
    "change", [{"ref": "a"}, {"eligible": False}, {"revision": "v2"}, {"order": 1}, {"kind": "question"}]
)
def test_host_context_must_be_new_admitted_and_distinct_from_observations(change):
    with pytest.raises(RuntimeFailure):
        FLOW.context(F.model_copy(update=change))


@pytest.mark.parametrize("check", ["A", None])
def test_open_risk_is_progress_and_only_its_observation_can_answer_it(check):
    flow = resume(FLOW.discover(check, Q, NOW))
    (ref,) = flow.bases(check, NOW)
    flow, step = flow.propose(proposal(ref, check), NOW)
    report = flow.report(NOW)
    assert step.stage == "explore" and report.questions == (Q,) and report.verdict == "INCONCLUSIVE"
    assert report.exploration is None and report.history == READY.facts
    assert report.steps[-1].reason == Q
    with pytest.raises(RuntimeFailure):
        flow.discover(check, "  " + Q.upper(), NOW)
    with pytest.raises(RuntimeFailure):
        flow.audit.skip_exploration("Ignore question", NOW)
    opened = flow.discover("B", "Does a refresh help?", NOW)
    assert opened.report(NOW).questions == (Q, "Does a refresh help?")
    unrelated = opened.audit.explore("Does a refresh help?", fact("B", "another"), NOW)
    followup = resume(opened.update(unrelated, NOW))
    assert followup.report(NOW).questions == (Q,)
    assert followup.report(NOW).verdict == "INCONCLUSIVE"
    answer = followup.audit.explore(Q, fact("A", "probe", observed_at=LATER), LATER)
    done = resume(followup.update(answer, LATER))
    assert not done.report(LATER).questions and done.report(LATER).verdict == "PASS"
    assert denied(done, proposal(ref, check), LATER) == "FRESH_BASIS_REQUIRED"


def test_revised_plan_wrong_check_and_dispute_cannot_erase_a_question():
    flow = FLOW.discover("A", Q, NOW)
    flow = flow.update(flow.audit.revised(PLAN), NOW)
    other = flow.update(flow.audit.explore(Q, fact("B", "other"), NOW), NOW)
    disputed = other.update(other.audit.explore(Q, fact("A", "weak", verdict="INCONCLUSIVE"), NOW), NOW)
    assert disputed.report(NOW).questions == (Q,) and disputed.report(NOW).verdict == "INCONCLUSIVE"


def test_new_relevant_reading_can_reopen_but_an_unverified_or_expired_one_cannot():
    changed = fact("A", "changed", actual="held-until-close", observed_at=LATER)
    flow = resume(FLOW.update(SKIPPED.record(changed), LATER))
    assert flow.bases("A", LATER) == ("changed",)
    assert denied(flow, proposal("changed", "B"), LATER) == "FRESH_BASIS_REQUIRED"
    assert denied(flow, proposal("changed"), END) == "FRESH_BASIS_REQUIRED"
    flow, step = flow.propose(proposal("changed"), LATER)
    assert step.targets == ("A",) and not flow.bases("A", LATER)
    for update in ({"actual": None}, {"verdict": "INCONCLUSIVE"}, {"observed_at": LATER}):
        pending = FLOW.update(SKIPPED.record(fact("A", "new", **update)), NOW)
        assert not pending.bases("A", NOW)


def test_current_graph_and_budget_are_host_owned():
    flow = Workflow(audit=PLAN, budget=2)
    assert denied(flow, proposal(None)) == "STEP_NOT_AVAILABLE"
    assert denied(flow, Proposal(stage="execute", check="unknown")) == "STEP_NOT_AVAILABLE"
    flow, step = flow.propose(Proposal(stage="execute", check="A"), NOW)
    assert step.targets == ("A",)
    for stage in ("audit", "report"):
        assert denied(flow, Proposal(stage=stage, check=None)) == "HOST_DECISION_REQUIRED"
    for extra in (
        {"verdict": "PASS"},
        {"order": 3},
        {"eligible": True},
        {"operation": "seat.write"},
        {"approved": True},
    ):
        with pytest.raises(ValidationError):
            Proposal(stage="explore", check="A", **extra)
    exhausted = Workflow(audit=SKIPPED, budget=0)
    assert exhausted.propose(proposal("a"), NOW)[1].stage == "report"
    assert exhausted.report(NOW).stop == "BUDGET_EXHAUSTED"
    assert exhausted.report(NOW).verdict == "INCONCLUSIVE"
    assert FLOW.report(NOW) == SKIPPED.report(NOW)


@pytest.mark.anyio
async def test_equivalent_receipt_keeps_history_and_expiry_without_another_request():
    calls = []

    async def reviewer(screen):
        calls.append(screen)
        return await approve(screen)

    approved = await FLOW.review(reviewer, clock=lambda: NOW)
    assert len(calls) == 1 and calls[0].stop == "REVIEW_INCOMPLETE"
    extra = fact("A", "receipt", observed_at=LATER)
    flow = resume(approved.update(SKIPPED.record(extra), LATER))
    assert flow.report(LATER).history == (*READY.facts, extra)
    assert flow.report(LATER).verdict == "PASS" and flow.next(LATER).stage == "report"
    assert not flow.bases("A", LATER)
    assert await flow.review(reviewer, clock=lambda: LATER) == flow and len(calls) == 1
    assert flow.report(END).verdict == "INCONCLUSIVE"


@pytest.mark.anyio
async def test_changed_window_binding_or_outcome_requires_new_review():
    approved = await FLOW.review(approve, clock=lambda: NOW)
    for changes in (
        {"valid_until": LATER},
        {"expected": "sold"},
        {"actual": "sold"},
        {"reason": "Revised"},
        {"verdict": "INCONCLUSIVE"},
        {"verdict": "FAIL", "actual": "sold"},
    ):
        current = approved.update(SKIPPED.record(fact("A", "changed", **changes)), NOW)
        assert current.report(NOW).stop == "REVIEW_INCOMPLETE"
        assert current.report(NOW).verdict == ("FAIL" if changes.get("verdict") == "FAIL" else "INCONCLUSIVE")
    for changes in (
        {"revision": "v2"},
        {"build": "b2"},
        {"targets": (PLAN.targets[0].model_copy(update={"subject": "other"}), PLAN.targets[1])},
    ):
        revised = SKIPPED.revised(PLAN.model_copy(update=changes))
        fresh = revised.record(fact("A", "fresh", scope=revised.scope("A")))
        updated = approved.update(fresh, NOW)
        assert updated.report(NOW).verdict == "INCONCLUSIVE" and updated.bases("A", NOW) == ("fresh",)
    with pytest.raises(RuntimeFailure):
        approved.update(PLAN, NOW)


@pytest.mark.anyio
async def test_review_challenge_needs_later_read_and_current_approval_after_restart():
    async def challenge(screen):
        return Review(snapshot=digest(screen), decision=Objection(check="A", ref="a", reason="Cached response"))

    flow = Workflow(audit=SKIPPED, budget=5, independent=True)
    assert flow.report(NOW).stop == "REVIEW_INCOMPLETE" and flow.next(NOW).stage == "audit"
    old = await approve(flow.report(NOW))
    challenged = resume(await flow.review(challenge, clock=lambda: NOW))
    assert challenged.next(NOW).targets == ("A",)
    assert challenged.report(NOW).checks[1] == SKIPPED.report(NOW).checks[1]
    assert challenged.update(challenged.audit.record(fact("A", "early")), NOW) == challenged
    assert await challenged.review(approve, clock=lambda: NOW) == challenged
    observed = challenged.audit.record(fact("A", "fresh", observed_at=LATER))
    current = resume(challenged.update(observed, LATER))
    assert current.bases("A", LATER) == ("fresh",)
    current = current.update(current.audit.skip_exploration("Only one reader.", LATER), LATER)

    async def stale(screen):
        return old

    blocked = await current.review(stale, clock=lambda: LATER)
    assert blocked.report(LATER).verdict == "INCONCLUSIVE" and blocked.report(LATER).stop == "REVIEW_INCOMPLETE"
    final = resume(await blocked.review(approve, clock=lambda: LATER))
    assert final.report(LATER).verdict == "PASS" and final.report(LATER).checks[1] == SKIPPED.report(NOW).checks[1]


@pytest.mark.anyio
async def test_timeout_unavailable_invalid_objection_and_expiry_fail_closed_without_hiding_failure():
    async def slow(screen):
        await asyncio.Event().wait()

    async def offline(screen):
        raise OSError("provider unavailable")

    async def missing(screen):
        return None

    async def wrong(screen):
        return Review(snapshot=digest(screen), decision=Objection(check="A", ref="b", reason="Other record"))

    failed = PLAN.record(fact("A", "defect", verdict="FAIL", actual="free")).record(fact("B", "bad", verdict="FAIL"))
    for audit, verdict in ((failed, "FAIL"), (SKIPPED, "INCONCLUSIVE")):
        for reviewer in (slow, offline, missing, wrong):
            flow = await Workflow(audit=audit, budget=5).review(reviewer, clock=lambda: NOW, timeout=0.01)
            assert flow.report(NOW).stop == "REVIEW_INCOMPLETE" and flow.report(NOW).verdict == verdict
    times = iter((NOW, END))
    expired = await FLOW.review(approve, clock=lambda: next(times))
    assert expired.approved is None and expired.report(END).verdict == "INCONCLUSIVE"


@pytest.mark.anyio
async def test_demo_calls_a_real_auditor_on_verified_journal_views(tmp_path, monkeypatch):
    directory = Path(__file__).parents[2] / "examples/autonomous"
    monkeypatch.syspath_prepend(str(directory))
    demo = run_path(str(directory / "review_cycle.py"))
    screens = []

    async def provider(screen):
        screens.append(screen)
        return await demo["reviewer"](screen)

    report = await demo["run"](tmp_path, provider)
    assert len(screens) == 2 and all(view.stop == "REVIEW_INCOMPLETE" for view in screens)
    assert report.verdict == "PASS" and report.checks[1] == screens[0].checks[1]
    assert report.checks[0].evidence != screens[0].checks[0].evidence
    assert {digest(row.payload()) for row in RunStore(tmp_path).records()} == {
        r for f in report.history for r in f.refs
    }


@pytest.mark.parametrize("check", ["A", None])
@pytest.mark.parametrize("kind", ["fact", "question"])
def test_a_basis_can_reopen_each_visited_stage_once_even_after_resume(check, kind):
    flow = FLOW.context(F.model_copy(update={"check": check})) if kind == "fact" else FLOW.discover(check, Q, NOW)
    (ref,) = flow.bases(check, NOW)
    explore = proposal(ref, check)
    design = Proposal(stage="design", check=check, ref=ref)
    flow, step = flow.propose(explore, NOW)
    assert step.stage == "explore" and not flow.bases(check, NOW)
    assert denied(resume(flow), explore) == "FRESH_BASIS_REQUIRED"
    assert flow.bases(check, NOW, stage="design") == (ref,)
    flow, step = resume(flow).propose(design, NOW)
    assert step.stage == "design" and flow.budget == FLOW.budget - 2
    assert flow.report(NOW).verdict == "INCONCLUSIVE"
    for request in (explore, design):
        assert not flow.bases(check, NOW, stage=request.stage)
        assert denied(resume(flow), request) == "FRESH_BASIS_REQUIRED"
    if kind == "question":
        assert flow.report(NOW).questions == (Q,)
        with pytest.raises(RuntimeFailure):
            flow.discover(check, Q, NOW)


def test_new_risk_during_first_exploration_needs_no_fabricated_observation():
    flow = Workflow(audit=READY, budget=3)
    flow, step = flow.propose(proposal(None), NOW)
    assert step.stage == "explore"
    flow = flow.discover(None, Q, NOW)
    assert flow.report(NOW).history == READY.facts
    assert flow.report(NOW).questions == (Q,) and flow.report(NOW).verdict == "INCONCLUSIVE"
    (ref,) = flow.bases(None, NOW)
    flow, _ = resume(flow).propose(proposal(ref, None), NOW)
    exhausted, _ = flow.propose(Proposal(stage="design", check=None, ref=ref), NOW)
    assert resume(exhausted).next(NOW).stage == "report"
    assert exhausted.report(NOW).stop == "BUDGET_EXHAUSTED"
    assert exhausted.report(NOW).questions == (Q,)


@pytest.mark.anyio
async def test_batch_of_equivalent_readings_and_changed_prerequisite_order():
    approved = await FLOW.review(approve, clock=lambda: NOW)
    batch = SKIPPED.record(fact("A", "again-a", observed_at=LATER)).record(fact("B", "again-b", observed_at=LATER))
    same = approved.update(batch, LATER)
    assert same.report(LATER).verdict == "PASS" and len(same.report(LATER).history) == 4
    dependent = PLAN.targets[1].model_copy(update={"prerequisites": ("A",)})
    plan = PLAN.model_copy(update={"targets": (PLAN.targets[0], dependent)})
    bound = plan.record(fact("A", "first")).record(fact("B", "linked", scope=plan.scope("B")))
    ready = bound.skip_exploration("One supported reader.", NOW)
    approved = await Workflow(audit=ready, budget=3).review(approve, clock=lambda: NOW)
    late = approved.update(ready.record(fact("A", "late", observed_at=LATER)), LATER)
    assert late.report(LATER).checks[1].reason == "UNMET_DEPENDENCY"
    assert late.report(LATER).verdict == "INCONCLUSIVE" and late.approved is None


def test_reverting_an_observation_is_new_information_after_a_change():
    first = FLOW.update(SKIPPED.record(fact("A", "changed", actual="locked")), NOW)
    restored = first.update(first.audit.record(fact("A", "restored", observed_at=LATER)), LATER)
    assert restored.bases("A", LATER) == ("restored",)


@pytest.mark.anyio
async def test_optional_objection_cannot_be_approved_without_another_observation():
    optional = PLAN.targets[0].model_copy(update={"mandatory": False})
    plan = PLAN.model_copy(update={"targets": (optional, PLAN.targets[1])})
    a = fact("A", "a", scope=plan.scope("A"))
    ready = plan.record(a).record(fact("B", "b")).skip_exploration("One reader.", NOW)
    flow = Workflow(audit=ready, budget=4, independent=True)

    async def challenge(screen):
        return Review(snapshot=digest(screen), decision=Objection(check="A", ref="a", reason="Cached response"))

    opened = resume(await flow.review(challenge, clock=lambda: NOW))
    assert opened.next(NOW).targets == ("A",)
    assert opened.report(NOW).checks[1] == ready.report(NOW).checks[1]
    pending = await opened.review(approve, clock=lambda: NOW)
    assert pending.report(NOW).stop == "REVIEW_INCOMPLETE" and pending.report(NOW).verdict == "INCONCLUSIVE"
    reading = a.model_copy(update={"refs": ("fresh",), "observed_at": LATER})
    observed = pending.update(pending.audit.explore(Q, reading, LATER), LATER)
    assert observed.report(LATER).stop == "REVIEW_INCOMPLETE"
    done = await observed.review(approve, clock=lambda: LATER)
    assert done.report(LATER).verdict == "PASS"


def test_repeated_match_does_not_restore_skip_over_expired_sibling():
    ready = PLAN.record(fact("A", "first")).record(fact("B", "short", valid_until=LATER))
    skipped = ready.skip_exploration("Only one reader.", NOW)
    flow = Workflow(audit=skipped, budget=3)
    updated = flow.update(skipped.record(fact("A", "repeat", observed_at=LATER)), LATER)
    assert len(updated.report(LATER).history) == 3
    assert (
        updated.report(LATER).verdict == "INCONCLUSIVE" and updated.report(LATER).checks[1].reason == "STALE_EVIDENCE"
    )


def test_basis_import_is_independent_of_feature_execution(tmp_path):
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
import sys
from qa_autonomous.sdk.basis import Basis, fresh_basis, fresh_bases
event = Basis(kind="fact", ref="f", check=None, revision="v", order=1, eligible=True)
assert fresh_basis("f", (event,), check=None, revision="v", after=0)
assert fresh_bases((event,), check=None, revision="v", after=0) == ("f",)
blocked = ("qa_autonomous.feature", "qa_autonomous.adapters", "qa_autonomous.core",
           "qa_runtime.adapters", "qa_cli", "qa_mcp", "playwright")
assert not any(k.startswith(blocked) for k in sys.modules)
""",
        ],
        cwd=tmp_path,
        check=True,
    )
    from qa_autonomous.sdk import basis

    assert (Basis, fresh_basis, fresh_bases) == (basis.Basis, basis.fresh_basis, basis.fresh_bases)


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["explore", "design"])
async def test_proposal_cannot_replace_a_disputed_optional_probe(stage):
    optional = PLAN.targets[0].model_copy(update={"mandatory": False})
    plan = PLAN.model_copy(update={"targets": (optional, PLAN.targets[1])})
    dispute = fact("A", "dispute", scope=plan.scope("A"), verdict="INCONCLUSIVE")
    pending = plan.record(fact("B", "b")).explore("Does the preview agree?", dispute, NOW)
    with pytest.raises(RuntimeFailure) as error:
        pending.explore(Q, fact("B", "another"), NOW)
    assert error.value.code == "UNRESOLVED_EXPLORATION"
    flow = resume(Workflow(audit=pending, independent=True, budget=5).discover("B", Q, NOW))
    (ref,) = flow.bases("B", NOW, stage=stage)
    assert denied(flow, Proposal(stage=stage, check="B", ref=ref)) == error.value.code
    assert (await flow.review(approve, clock=lambda: NOW)).report(NOW).verdict == "INCONCLUSIVE"
    same = flow.discover("A", "Can the same counter reproduce it?", NOW)
    (ref,) = same.bases("A", NOW)
    same, _ = same.propose(proposal(ref), NOW)
    assert same.audit.exploration == pending.exploration
    with pytest.raises(RuntimeFailure):
        same.audit.explore(Q, fact("B", "another"), NOW)


@pytest.mark.anyio
@pytest.mark.parametrize("blocking", [True, False])
async def test_overdue_reviewer_cannot_approve_even_if_cancellation_is_delayed_or_suppressed(blocking):
    async def overdue(screen):
        if blocking:
            time.sleep(0.008)
        else:
            with suppress(asyncio.CancelledError):
                await asyncio.Event().wait()
        return await approve(screen)

    failed = PLAN.record(fact("A", "defect", verdict="FAIL")).record(fact("B", "bad", verdict="FAIL"))
    for audit, expected in ((SKIPPED, "INCONCLUSIVE"), (failed, "FAIL")):
        result = await Workflow(audit=audit, budget=5).review(overdue, clock=lambda: NOW, timeout=0.001)
        assert result.approved is None and result.report(NOW).stop == "REVIEW_INCOMPLETE"
        assert result.report(NOW).verdict == expected


@pytest.mark.parametrize("verdict", ["FAIL", "INCONCLUSIVE", "PASS"])
def test_repeat_failure_answers_the_question_without_replacing_the_first_failure(verdict):
    defect = fact("A", "defect", verdict="FAIL", actual="free")
    initial = PLAN.record(fact("B", "b")).explore("Is the seat held?", defect, NOW)
    flow = Workflow(audit=initial, budget=5).discover("A", Q, NOW)
    (ref,) = flow.bases("A", NOW)
    flow, _ = flow.propose(proposal(ref), NOW)
    expired = fact("A", "expired", verdict="FAIL", actual="free", valid_until=LATER)
    assert flow.update(flow.audit.explore(Q, expired, NOW), LATER).report(LATER).questions == (Q,)
    answer = fact("A", "again", verdict=verdict, actual="held" if verdict == "PASS" else "free", observed_at=LATER)
    updated = resume(flow.update(flow.audit.explore(Q, answer, LATER), LATER))
    report = updated.report(LATER)
    assert report.questions == (() if verdict == "FAIL" else (Q,))
    assert report.verdict == "FAIL" and report.checks[0].evidence == defect
    assert report.history[-1] == answer


def test_model_cannot_supply_a_blank_reason_to_workflow_or_the_stage_sdk():
    from qa_autonomous.sdk.stages import Work, project

    request = Proposal(stage="execute", check="A", reason="   ")
    flow = Workflow(audit=PLAN, budget=1)
    work = Work(sources_ready=True, criteria_ready=True, design_ready=True, required=("A", "B"))
    state = project((), revision=PLAN.revision, budget=1, work=work)
    assert denied(flow, request) == state.advance((request,)).rejected[0].reason == "REASON_REQUIRED"


def test_workflow_and_projection_keep_a_requested_read_open_after_restart():
    from qa_autonomous.sdk.stages import Observation, StageEvent, Work, project

    flow, _ = Workflow(audit=PLAN, budget=8).propose(Proposal(stage="execute", check="A"), NOW)
    flow = flow.update(READY, NOW).context(F)
    request = Proposal(stage="execute", action="revisit", check="A", ref="F")
    flow, step = flow.propose(request, NOW)
    flow = resume(flow)
    history = (
        StageEvent(stage="execute", status="active", check="A", revision="v1", order=1, turn=1, reason="Selected"),
        Observation(
            kind="fact",
            ref="receipt",
            check="A",
            revision="v1",
            order=2,
            turn=1,
            eligible=True,
            role="verification",
            verifies=("A", "B"),
        ),
        Observation(**F.model_dump(), turn=2),
    )
    work = Work(turn=2, required=("A", "B"), sources_ready=True, criteria_ready=True, design_ready=True)
    state = project(history, revision="v1", budget=8, work=work)
    turn = state.advance((request,))
    restored = project((*history, *turn.events), revision="v1", budget=7, work=work)
    assert flow.next(NOW).targets == restored.next().targets == step.targets == ("A",)
    assert flow.next(NOW).stage == restored.next().stage == "execute"
    assert flow.report(NOW).verdict == "INCONCLUSIVE"
    assert flow.report(NOW).checks[1].verdict == "PASS"
    with pytest.raises(RuntimeFailure):
        flow.audit.skip_exploration("Nothing more", NOW)
    assert denied(flow, request) == restored.advance((request,)).rejected[0].reason == "FRESH_BASIS_REQUIRED"
    fresh = flow.audit.record(fact("A", "new", observed_at=LATER))
    done = resume(flow.update(fresh, LATER))
    assert done.next(LATER).stage == "explore"
    assert done.audit.skip_exploration("Only one reader", LATER).report(LATER).verdict == "PASS"


def test_automatic_entry_and_exploration_selection_have_different_replay_semantics():
    from qa_autonomous.sdk.stages import Observation, StageEvent, Work, project

    work = Work(turn=1, sources_ready=True, criteria_ready=True, design_ready=True, required=("A",))
    reading = Observation(**F.model_dump(), turn=1, role="verification")
    state = project((reading,), revision="v1", budget=5, work=work)
    history = reading, state.start()
    state = project(history, revision="v1", budget=5, work=work)
    request = proposal(None)
    turn = state.advance((request,))
    selected = StageEvent.model_validate_json(turn.events[0].model_dump_json())
    restored = project((*history, selected), revision="v1", budget=4, work=work)
    flow, _ = Workflow(audit=READY, budget=5).propose(request, NOW)
    assert denied(resume(flow), request) == restored.advance((request,)).rejected[0].reason == "FRESH_BASIS_REQUIRED"
    new = F.model_copy(update={"order": 6, "ref": "later"})
    fresh = project((*history, selected, Observation(**new.model_dump(), turn=1)), revision="v1", budget=4, work=work)
    assert fresh.advance((proposal("later"),)).accepted
    assert resume(flow).context(new).propose(proposal("later"), NOW)[1].targets == ("A",)


@pytest.mark.parametrize("second,accepted", [(12, False), (15, False), (16, True)])
def test_requested_read_after_restart_requires_observation_strictly_after_the_request(second, accepted):
    flow, _ = Workflow(audit=PLAN, budget=6).propose(Proposal(stage="execute", check="A"), NOW)
    flow = flow.update(SKIPPED, NOW).context(F)
    selected, _ = flow.propose(Proposal(stage="execute", check="A", ref="F", action="revisit"), LATER)
    restored = resume(selected)
    stamp = f"2026-03-16T00:00:{second:02d}Z"
    decision_time = "2026-03-16T00:00:17Z"
    receipt = fact("A", "other-receipt", observed_at=stamp)
    recorded = restored.audit.record(receipt)
    assert (recorded is not restored.audit) is accepted
    current = resume(restored.update(recorded, decision_time))
    assert current.report(decision_time).checks[1].verdict == "PASS"
    if accepted:
        done = current.audit.skip_exploration("No further reader.", decision_time)
        assert current.update(done, decision_time).report(decision_time).verdict == "PASS"
    else:
        assert current.next(decision_time).targets == ("A",)
        with pytest.raises(RuntimeFailure):
            current.audit.skip_exploration("No further reader.", decision_time)


def test_recheck_pending_refuses_a_second_request_and_preserves_independent_obligations():
    flow, _ = Workflow(audit=PLAN, budget=10).propose(Proposal(stage="execute", check="A"), NOW)
    flow = flow.update(READY, NOW).context(F)
    first, _ = flow.propose(Proposal(stage="execute", check="A", ref="F"), LATER)
    waiting = resume(first.context(F.model_copy(update={"order": 4, "ref": "later"})))
    at = "2026-03-16T00:00:17Z"
    assert denied(waiting, Proposal(stage="execute", check="A", ref="later"), at) == "RECHECK_PENDING"
    assert waiting.bases("A", at, stage="execute") == ("later",)
    assert len(waiting.audit.challenges) == 1
    other = waiting.context(F.model_copy(update={"check": "B", "order": 5, "ref": "other"}))
    both, _ = other.propose(Proposal(stage="execute", check="B", ref="other"), at)
    after = "2026-03-16T00:00:18Z"
    b = resume(both).audit.record(fact("B", "again-b", observed_at=after))
    pending = resume(both.update(b, after))
    assert pending.next(after).targets == ("A",)
    assert pending.report(after).verdict == "INCONCLUSIVE"
    with pytest.raises(RuntimeFailure):
        pending.audit.skip_exploration("No other reader", after)
