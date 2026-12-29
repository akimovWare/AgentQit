"""Decisions are reproducible without a model, execution host or clock."""

import subprocess
import sys

import pytest
from pydantic import ValidationError

from qa_autonomous.feature.audit import Audit, Evidence, Report, Target
from qa_autonomous.sdk.design import Gap, Requirement, Source
from qa_autonomous.sdk.messages import digest
from qa_runtime.errors import RuntimeFailure

EARLY = "2026-03-16T00:00:00Z"
NOW = "2026-03-16T00:00:10Z"
LATER = "2026-03-16T00:00:20Z"
RULE = Source(ref="policy", kind="requirement", revision="r1", excerpt="Keep a reserved seat.")
CRITERION = Requirement(name="reserve", source="policy", behavior=RULE.excerpt, priority="high", risk="Double booking")
TARGETS = tuple(
    Target(check=k, criterion="reserve", subject=f"seat-{k}", operation="seat.read", binding=digest(k))
    for k in ("one", "two")
)
START = Audit(run="test", revision="rev", build="b1", pins=(("policy", "r1"),))
PLAN = START.model_copy(update={"sources": (RULE,), "criteria": (CRITERION,), "targets": TARGETS})


def evidence(check, ref, verdict="PASS", **changes):
    values = dict(
        check=check,
        scope=changes.get("scope") or PLAN.scope(check),
        refs=(ref,),
        observed_at=NOW,
        valid_until=LATER,
        verdict=verdict,
        expected="reserved",
        actual="reserved" if verdict == "PASS" else "available",
        reason="Evaluated against seat policy",
    )
    return Evidence(**(values | changes))


def passed():
    return PLAN.record(evidence("one", "first")).record(evidence("two", "second"))


def test_import_needs_no_adapters_or_fixtures():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from qa_autonomous.feature.audit import Audit
assert not any(k.startswith(('qa_autonomous.adapters', 'qa_autonomous.feature.fixtures',
                             'qa_autonomous.core', 'qa_cli', 'qa_mcp')) for k in sys.modules)
""",
        ],
        check=True,
    )


def test_require_sources_revisions_grounding_and_mandatory_design():
    assert START.next(NOW).stage == "sources"
    for source in (RULE.model_copy(update={"revision": "old"}), RULE.model_copy(update={"excerpt": " "})):
        assert PLAN.model_copy(update={"sources": (source,)}).next(NOW).stage == "sources"
    assert START.model_copy(update={"sources": (RULE,)}).next(NOW).stage == "criteria"
    for kind in ("context", "change", "existing"):
        hypothesis = PLAN.model_copy(update={"sources": (RULE.model_copy(update={"kind": kind}),)})
        assert hypothesis.next(NOW).stage == "criteria"
        assert hypothesis.report(NOW).verdict == "INCONCLUSIVE"
    assert PLAN.model_copy(update={"questions": ("Which seats?",)}).next(NOW).stage == "criteria"
    for targets in ((), (TARGETS[0].model_copy(update={"mandatory": False}),)):
        incomplete = PLAN.model_copy(update={"targets": targets})
        assert incomplete.next(NOW).stage == "design"
        assert incomplete.report(NOW).verdict == "INCONCLUSIVE"
    with pytest.raises(ValidationError):
        Audit(**(PLAN.model_dump() | {"targets": (TARGETS[0], TARGETS[0])}))


def test_execution_then_exploration_then_mandatory_audit():
    assert PLAN.next(NOW).targets == ("one", "two")
    first = PLAN.record(evidence("one", "first"))
    assert first.next(NOW).targets == ("two",)
    assert first.review(NOW).stage == "design"
    assert first.report(NOW).verdict == "INCONCLUSIVE"
    good = passed()
    assert good.next(NOW).stage == good.review(NOW).stage == "explore"
    assert good.report(NOW).verdict == "INCONCLUSIVE"
    with pytest.raises(RuntimeFailure):
        good.skip_exploration("   ")
    done = good.skip_exploration("No other observable state is exposed in this scope.")
    assert done.next(NOW).stage == "audit"
    assert done.review(NOW).stage == "report"
    assert done.report(NOW).verdict == "PASS"
    assert "Skipped" in done.report(NOW).text()
    assert done.report(NOW, stop="BUDGET_EXHAUSTED").verdict == "INCONCLUSIVE"
    assert PLAN.skip_exploration("No time").report(NOW).verdict == "INCONCLUSIVE"


@pytest.mark.parametrize(
    "changes",
    [
        {"actual": None},
        {"actual": "  "},
        {"expected": None},
        {"observed_at": EARLY, "valid_until": NOW},
        {"observed_at": LATER, "valid_until": "2026-04-01T00:00:00Z"},
    ],
)
def test_empty_expired_or_future_readings_cannot_complete(changes):
    plan = PLAN.record(evidence("one", "a", **changes)).record(evidence("two", "b")).skip_exploration("Limited scope")
    report = plan.report(NOW)
    assert report.verdict == "INCONCLUSIVE"
    assert report.next.targets == ("one",)
    assert report.checks[1].verdict == "PASS"


def test_replay_does_not_count_as_exploration_or_reopen_work():
    good = passed()
    assert good.record(good.facts[0]) is good
    assert good.explore("Other session?", good.facts[0], NOW) is good
    assert good.record(evidence("one", "old", "FAIL", observed_at=EARLY)) is good
    assert good.explore("Other session?", evidence("two", "old", observed_at=EARLY, valid_until=NOW), NOW) is good
    with pytest.raises(RuntimeFailure):
        good.record(evidence("two", "first"))
    with pytest.raises(RuntimeFailure):
        good.explore("", evidence("one", "new"), NOW)
    with pytest.raises(RuntimeFailure):
        good.record(evidence("one", "new", scope=PLAN.scope("two")))


def test_only_the_disputed_target_reopens_and_the_original_report_survives():
    good = passed()
    snapshot = good.report(NOW)
    disputed = good.explore("Does a second session agree?", evidence("one", "third", "INCONCLUSIVE"), NOW)
    assert disputed.next(NOW).stage == "audit"
    assert disputed.review(NOW).stage == "design" and disputed.review(NOW).targets == ("one",)
    assert disputed.report(NOW).checks[1] == snapshot.checks[1]
    direct = TARGETS[0].model_copy(update={"binding": digest("direct")})
    revised = disputed.revised(PLAN.model_copy(update={"targets": (direct, TARGETS[1])}))
    assert revised.next(NOW).targets == ("one",)
    assert revised.facts == disputed.facts
    with pytest.raises(RuntimeFailure):
        revised.record(good.facts[0])
    fixed = revised.record(evidence("one", "fresh", scope=revised.scope("one")))
    assert fixed.report(NOW).verdict == "PASS"
    assert Report.model_validate_json(snapshot.model_dump_json()) == good.report(NOW)
    assert Audit.model_validate_json(fixed.model_dump_json()).report(NOW).text() == fixed.report(NOW).text()
    assert fixed.report(LATER).next.stage == "design"


def test_closed_failure_and_local_blocker_are_independent():
    blocked = PLAN.model_copy(update={"gaps": (Gap(reason="NO_FIXTURE", ref="one"),)})
    assert blocked.next(NOW).targets == ("two",)
    failed = blocked.record(evidence("two", "defect", "FAIL"))
    assert failed.next(NOW).stage == "audit"
    assert failed.review(NOW).targets == ("one",)
    report = failed.record(evidence("two", "redundant")).report(NOW, stop="DEADLINE")
    assert report.verdict == "FAIL" and report.checks[1].evidence.refs == ("defect",)
    assert "1/2" in report.text() and "NO_FIXTURE" in report.text()
    assert report.history[-1].refs == ("redundant",)


@pytest.mark.parametrize("change", ["build", "revision", "source", "subject", "run"])
def test_scopes_never_transfer(change):
    if change == "source":
        plan = PLAN.model_copy(update={"sources": (RULE.model_copy(update={"excerpt": "New policy"}),)})
    elif change == "subject":
        plan = PLAN.model_copy(update={"targets": (TARGETS[0].model_copy(update={"subject": "new"}),)})
    else:
        plan = PLAN.model_copy(update={change: "new"})
    with pytest.raises(RuntimeFailure):
        plan.record(evidence("one", "prior"))
    if change == "run":
        with pytest.raises(RuntimeFailure):
            passed().revised(plan)
    else:
        assert passed().revised(plan).next(NOW).stage == "execute"


def test_reverting_a_binding_or_removing_a_check_cannot_resurrect_a_pass():
    old = passed().skip_exploration("Isolated scope")
    revised = old.revised(PLAN.model_copy(update={"build": "other"}))
    assert revised.revised(PLAN).next(NOW).targets == ("one", "two")
    partial = PLAN.model_copy(update={"targets": TARGETS[:1]})
    dropped = old.revised(partial).revised(partial)
    assert dropped.review(NOW).targets == ("two",)
    assert dropped.report(NOW).verdict == "INCONCLUSIVE"


def test_redundant_success_cannot_silence_a_dispute():
    disputed = passed().explore("Can the seat change?", evidence("two", "conflict", "INCONCLUSIVE"), NOW)
    report = disputed.record(evidence("two", "again")).report(NOW)
    assert report.next.targets == ("two",)
    assert report.checks[1].verdict == "INCONCLUSIVE" and "again" in report.checks[1].redundant
    assert "Additional matches" in report.text()


def test_unavailable_criterion_does_not_prevent_independent_work():
    extra = CRITERION.model_copy(update={"name": "other"})
    audit = PLAN.model_copy(update={"criteria": (CRITERION, extra), "gaps": (Gap(reason="missing", ref="other"),)})
    assert audit.next(NOW).targets == ("one", "two")
    checked = audit.record(evidence("one", "a")).record(evidence("two", "b"))
    assert checked.next(NOW).stage == "design"
    assert checked.report(NOW).next.targets == ("other",)


def test_exploration_needs_prior_observation_and_report_records_missing_pins():
    with pytest.raises(RuntimeFailure):
        PLAN.explore("Any competing reader?", evidence("one", "first"), NOW)
    report = START.report(NOW, stop="DEADLINE")
    assert report.pins == START.pins
    assert report.gaps == (Gap(ref="policy", reason="UNVERIFIED_SOURCE"),)
    assert PLAN.report(NOW).gaps[0].reason == "NOT_OBSERVED"


def test_invalid_scope_window_and_unexplained_omission_are_rejected():
    with pytest.raises(RuntimeFailure):
        PLAN.scope("other")
    with pytest.raises(ValidationError):
        evidence("one", "first", valid_until=NOW)
    with pytest.raises(ValidationError):
        Audit(**(PLAN.model_dump() | {"exploration": "  "}))


def test_expiry_blocks_previously_met_indirect_dependencies():
    middle = TARGETS[1].model_copy(update={"prerequisites": ("one",)})
    last = middle.model_copy(update={"check": "three", "prerequisites": ("two",)})
    plan = PLAN.model_copy(update={"targets": (last, middle, TARGETS[0])})
    for target in plan.targets:
        plan = plan.record(
            evidence(
                target.check,
                target.check,
                scope=plan.scope(target.check),
                observed_at=EARLY,
                valid_until=NOW if target.check == "one" else LATER,
            )
        )
    checked = plan.skip_exploration("Offline scope")
    assert checked.report(EARLY).verdict == "PASS"
    expired = checked.report(NOW)
    assert expired.verdict == "INCONCLUSIVE"
    assert [c.reason for c in expired.checks] == ["UNMET_DEPENDENCY", "UNMET_DEPENDENCY", "STALE_EVIDENCE"]


def test_reordered_sources_cannot_hide_a_dropped_failure():
    change = Source(ref="change", kind="change", revision="v4", excerpt="Seat selection changed.")
    plan = PLAN.model_copy(update={"sources": (RULE, change), "pins": (*PLAN.pins, ("change", "v4"))})
    failed = plan.record(evidence("one", "bad", "FAIL", scope=plan.scope("one")))
    done = failed.record(evidence("two", "good", scope=plan.scope("two"))).skip_exploration("Offline scope")
    reversed_plan = plan.model_copy(update={"sources": (change, RULE), "pins": tuple(reversed(plan.pins))})
    assert done.revised(reversed_plan).report(NOW).verdict == "FAIL"
    dropped = done.revised(reversed_plan.model_copy(update={"targets": TARGETS[1:]}))
    report = dropped.skip_exploration("Reviewed all current checks").report(NOW)
    assert report.verdict == "INCONCLUSIVE" and report.next.targets == ("one",)


def test_repeated_dispute_after_last_pass_is_idempotent():
    one = PLAN.model_copy(update={"targets": TARGETS[:1]}).record(evidence("one", "initial"))
    conflict = evidence("one", "dispute", "INCONCLUSIVE")
    disputed = one.explore("Second reader?", conflict, NOW)
    assert disputed.explore("Second reader?", conflict, NOW) is disputed
    assert disputed.review(NOW).targets == ("one",)


def test_dependent_reading_cannot_precede_its_prerequisite_even_when_both_are_fresh():
    dependent = TARGETS[1].model_copy(update={"prerequisites": ("one",)})
    plan = PLAN.model_copy(update={"targets": (dependent, TARGETS[0])})
    observed = plan.record(evidence("two", "too-early", scope=plan.scope("two"), observed_at=EARLY))
    checked = observed.record(evidence("one", "later")).skip_exploration("Offline scope")
    assert checked.report(NOW).checks[0].reason == "UNMET_DEPENDENCY"
    assert checked.report(NOW).verdict == "INCONCLUSIVE"
    assert checked.next(EARLY).stage != "execute"


def test_target_prerequisites_round_trip_and_reject_invalid_links():
    dependent = TARGETS[1].model_copy(update={"prerequisites": ("one",)})
    plan = Audit(**(PLAN.model_dump() | {"targets": (dependent, TARGETS[0])}))
    assert Audit.model_validate_json(plan.model_dump_json()).targets[0].prerequisites == ("one",)
    assert plan.next(NOW).targets == ("one",)
    with pytest.raises(ValidationError):
        Target(**(TARGETS[0].model_dump() | {"unknown_link": ("two",)}))
    for links in (("unknown",), ("one",), ("two", "two")):
        invalid = TARGETS[0].model_copy(update={"prerequisites": links})
        with pytest.raises(ValidationError):
            Audit(**(PLAN.model_dump() | {"targets": (invalid, dependent)}))
