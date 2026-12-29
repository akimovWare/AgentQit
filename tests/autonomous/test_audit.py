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
    assert PLAN.model_copy(update={"questions": ("Which seats?",)}).next(NOW).stage == "execute"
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
        good.skip_exploration("   ", NOW)
    done = good.skip_exploration("No other observable state is exposed in this scope.", NOW)
    assert done.next(NOW).stage == "audit"
    assert done.review(NOW).stage == "report"
    assert done.report(NOW).verdict == "PASS"
    assert "Skipped" in done.report(NOW).text()
    assert done.report(NOW, stop="BUDGET_EXHAUSTED").verdict == "INCONCLUSIVE"
    with pytest.raises(RuntimeFailure):
        PLAN.skip_exploration("No time", NOW)
    assert passed().next(NOW).stage == "explore"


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
    plan = PLAN.record(evidence("one", "a", **changes)).record(evidence("two", "b"))
    with pytest.raises(RuntimeFailure):
        plan.skip_exploration("Limited scope", NOW)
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
    fixed = revised.explore("Does the direct reader agree?", evidence("one", "fresh", scope=revised.scope("one")), NOW)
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
    old = passed().skip_exploration("Isolated scope", NOW)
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
    assert checked.next(NOW).stage == "explore"
    with pytest.raises(RuntimeFailure):
        checked.skip_exploration("No additional risk", NOW)
    stopped = checked.report(NOW, stop="NEEDS_DECISION")
    assert stopped.verdict == "INCONCLUSIVE" and stopped.exploration is None
    assert stopped.next.stage == "design" and stopped.next.targets == ("other",)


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
    checked = plan.skip_exploration("Offline scope", EARLY)
    assert checked.report(EARLY).verdict == "PASS"
    expired = checked.report(NOW)
    assert expired.verdict == "INCONCLUSIVE"
    assert [c.reason for c in expired.checks] == ["UNMET_DEPENDENCY", "UNMET_DEPENDENCY", "STALE_EVIDENCE"]


def test_reordered_sources_cannot_hide_a_dropped_failure():
    change = Source(ref="change", kind="change", revision="v4", excerpt="Seat selection changed.")
    plan = PLAN.model_copy(update={"sources": (RULE, change), "pins": (*PLAN.pins, ("change", "v4"))})
    failed = plan.record(evidence("one", "bad", "FAIL", scope=plan.scope("one")))
    done = failed.record(evidence("two", "good", scope=plan.scope("two")))
    reversed_plan = plan.model_copy(update={"sources": (change, RULE), "pins": tuple(reversed(plan.pins))})
    assert done.revised(reversed_plan).report(NOW).verdict == "FAIL"
    dropped = done.revised(reversed_plan.model_copy(update={"targets": TARGETS[1:]}))
    assert dropped.exploration is None
    report = dropped.report(NOW)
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
    checked = observed.record(evidence("one", "later"))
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


def test_unbound_requirement_without_a_gap_still_allows_the_ready_check():
    other = CRITERION.model_copy(update={"name": "refund"})
    audit = PLAN.model_copy(update={"criteria": (CRITERION, other), "targets": TARGETS[:1]})
    assert audit.next(NOW).targets == ("one",)
    checked = audit.record(evidence("one", "first"))
    assert checked.next(NOW).stage == "explore"
    with pytest.raises(RuntimeFailure):
        checked.skip_exploration("No additional risk", NOW)
    done = checked.explore("Does a second session agree?", evidence("one", "second-session"), NOW)
    assert done.next(NOW).stage == "audit"
    assert done.review(NOW).targets == ("refund",)
    assert done.report(NOW).verdict == "INCONCLUSIVE"
    assert done.report(NOW).gaps == (Gap(ref="refund", reason="UNCOVERED"),)


def test_disputed_criterion_cannot_supply_a_pass_or_hide_other_coverage_gaps():
    other = CRITERION.model_copy(update={"name": "refund"})
    missing = CRITERION.model_copy(update={"name": "duration"})
    second = TARGETS[1].model_copy(update={"criterion": "refund"})
    audit = PLAN.model_copy(
        update={
            "criteria": (CRITERION, other, missing),
            "targets": (TARGETS[0], second),
            "questions": ("Is the refund immediate?",),
            "gaps": (Gap(reason="open_question", ref="refund"),),
        }
    )
    assert audit.next(NOW).targets == ("one",)
    checked = audit.record(evidence("two", "ambiguous", scope=audit.scope("two"))).record(evidence("one", "first"))
    assert checked.next(NOW).targets == ("one",)
    report = checked.report(NOW, stop="NEEDS_DECISION")
    assert report.verdict == "INCONCLUSIVE" and report.checks[1].verdict == "INCONCLUSIVE"
    assert report.next.stage == "criteria" and report.next.targets == ("refund",)
    assert Gap(reason="UNCOVERED", ref="duration") in report.gaps


def test_skip_requires_current_complete_evidence_and_cannot_be_banked():
    first = PLAN.record(evidence("one", "first"))
    complete = first.record(evidence("two", "second"))
    blocked = complete.model_copy(update={"gaps": (Gap(reason="NO_FIXTURE", ref="two"),)})
    questioning = complete.model_copy(update={"questions": ("Does the release window matter?",)})
    for audit, at in ((PLAN, NOW), (first, NOW), (blocked, NOW), (questioning, NOW), (complete, LATER)):
        with pytest.raises(RuntimeFailure) as error:
            audit.skip_exploration("No additional risk", at)
        assert error.value.code == "EXPLORATION_NOT_READY" and audit.exploration is None
    assert complete.report(NOW).verdict == "INCONCLUSIVE"
    assert complete.next(NOW).stage == "explore"
    skipped = complete.skip_exploration("There is only one supported channel.", NOW)
    assert skipped.next(NOW).stage == "audit"
    assert skipped.report(NOW, stop="AUDIT_UNAVAILABLE").verdict == "INCONCLUSIVE"
    assert skipped.report(NOW).verdict == "PASS"
    repeated = skipped.record(evidence("one", "new"))
    assert repeated.next(NOW).stage == "audit" and repeated.report(NOW).verdict == "PASS"
    assert len(repeated.facts) == 3 and repeated.exploration == skipped.exploration
    assert repeated.record(evidence("one", "different", actual="other")).next(NOW).stage == "explore"
    assert repeated.record(evidence("one", "disputed", "INCONCLUSIVE")).exploration is None
    expired = evidence("one", "later", observed_at=LATER, valid_until="2026-03-16T00:01:00Z")
    assert repeated.record(expired).exploration is None


@pytest.mark.parametrize("linked", [True, False])
def test_reopening_a_question_cancels_the_skip_even_after_resolution(linked):
    done = passed().skip_exploration("All approved fixtures were used.", NOW)
    gaps = (Gap(reason="open_question", ref="reserve"),) if linked else ()
    opened = done.revised(PLAN.model_copy(update={"questions": ("Which seats?",), "gaps": gaps}))
    assert opened.exploration is None and opened.review(NOW).stage == "criteria"
    closed = opened.revised(PLAN)
    assert closed.next(NOW).stage == "explore" and closed.report(NOW).verdict == "INCONCLUSIVE"


def test_named_question_waits_for_an_answer_and_generic_stop_preserves_missing_design():
    extra = CRITERION.model_copy(update={"name": "refund"})
    partial = passed().model_copy(update={"criteria": (CRITERION, extra), "questions": ("What is the deadline?",)})
    generic = partial.report(NOW, stop="NEEDS_DECISION")
    assert generic.next.stage == "design" and generic.next.targets == ("refund",)
    linked = partial.model_copy(update={"gaps": (Gap(reason="open_question", ref="refund"),)})
    pending = linked.report(NOW, stop="NEEDS_DECISION")
    assert pending.next.stage == "criteria" and pending.next.targets == ("refund",)
    assert pending.verdict == generic.verdict == "INCONCLUSIVE"


def test_explained_empty_analysis_and_missing_input_remain_distinct():
    empty = START.model_copy(update={"sources": (RULE,)})
    assert empty.report(NOW).stop == empty.report(NOW, stop="  ").stop == "NEEDS_DECISION"
    reason = "The change only corrects punctuation."
    explained = empty.report(NOW, stop=reason)
    assert explained.verdict == "INCONCLUSIVE" and explained.stop == reason
    missing = START.report(NOW, stop=reason)
    assert missing.next.stage == "sources" and missing.verdict == "INCONCLUSIVE"
    assert missing.gaps == (Gap(ref="policy", reason="UNVERIFIED_SOURCE"),)


def test_challenge_requires_a_newer_observation_and_a_second_audit_of_the_same_binding():
    ready = passed().explore("Can the second seat be released?", evidence("two", "probe"), NOW)
    original = ready.report(NOW)
    assert original.verdict == "PASS"
    assert "challenges" not in original.model_dump() and "challenges" not in ready.model_dump()
    at = "2026-03-16T00:00:12Z"
    later = "2026-03-16T00:00:14Z"
    reason = "The observer was attached to a cached session."
    reopened = ready.challenge("one", "first", reason, at)
    assert reopened.scope("one") == ready.scope("one") and reopened.revision == ready.revision
    assert reopened.next(at).stage == "execute" and reopened.next(at).targets == ("one",)
    assert reopened.report(at).checks[1] == original.checks[1]
    assert reopened.report(at).verdict == "INCONCLUSIVE"
    assert reopened.record(ready.facts[0]) is reopened
    for stale in (NOW, at):
        assert reopened.record(evidence("one", "late-arrival", observed_at=stale)) is reopened
    with pytest.raises(RuntimeFailure):
        reopened.record(evidence("one", "first", observed_at=later))
    with pytest.raises(RuntimeFailure):
        reopened.challenge("one", "first", reason, at)
    reopened = Audit.model_validate_json(reopened.model_dump_json()).revised(PLAN)
    assert reopened.next(at).targets == ("one",)
    confirmed = reopened.record(evidence("one", "fresh", observed_at=later))
    assert confirmed.next(later).stage == "audit"
    interrupted = confirmed.report(later, stop="AUDIT_UNAVAILABLE")
    assert interrupted.verdict == "INCONCLUSIVE" and interrupted.stop == "AUDIT_UNAVAILABLE"
    assert confirmed.review(later).stage == "report"
    final = confirmed.report(later)
    assert final.verdict == "PASS" and final.checks[0].evidence.refs == ("fresh",)
    assert final.history[:-1] == original.history and original == ready.report(NOW)
    assert final.challenges[0].reason == reason and reason in final.text()
    assert Report.model_validate_json(final.model_dump_json()) == final


@pytest.mark.parametrize(
    ("check", "ref", "reason", "at"),
    [
        ("other", "first", "Wrong check", NOW),
        ("one", "unknown", "Unknown reference", NOW),
        ("one", "second", "Another subject", NOW),
        ("one", "first", "   ", NOW),
        ("one", "first", "Expired", LATER),
        ("one", "first", "Future", EARLY),
    ],
)
def test_invalid_objection_cannot_change_a_published_verdict(check, ref, reason, at):
    ready = passed().skip_exploration("No further probe is authorized.", NOW)
    original = ready.report(NOW)
    with pytest.raises(RuntimeFailure):
        ready.challenge(check, ref, reason, at)
    assert ready.report(NOW) == original and original.verdict == "PASS"


def test_challenge_retires_earlier_matches_and_transitive_dependents_only():
    middle = TARGETS[1].model_copy(update={"prerequisites": ("one",)})
    last = middle.model_copy(update={"check": "three", "prerequisites": ("two",)})
    separate = TARGETS[1].model_copy(update={"check": "independent"})
    plan = PLAN.model_copy(update={"targets": (last, separate, middle, TARGETS[0])})
    current = plan.record(evidence("one", "prior", observed_at=EARLY))
    for target in plan.targets:
        current = current.record(evidence(target.check, target.check, scope=plan.scope(target.check)))
    reopened = current.challenge("one", "one", "Reader freshness was not verified.", NOW)
    assert set(reopened.retired) == {"prior", "one", "two", "three"}
    assert reopened.next(NOW).targets == ("one",)
    assert reopened.report(NOW).checks[1].verdict == "PASS"
    assert [r.reason for r in reopened.report(NOW).checks[::2]] == ["UNMET_DEPENDENCY", "UNMET_DEPENDENCY"]
    for index, key in enumerate(("one", "two", "three"), 1):
        instant = f"2026-03-16T00:00:1{index}Z"
        assert reopened.next(instant).targets == (key,)
        reopened = reopened.record(evidence(key, f"fresh-{key}", observed_at=instant, scope=plan.scope(key)))
    assert reopened.next(instant).stage == "explore"
    assert reopened.skip_exploration("No further approved readers.", instant).report(instant).verdict == "PASS"


def test_challenge_cannot_erase_failure_or_resurrect_a_redundant_pass():
    failed = PLAN.record(evidence("one", "failure", "FAIL")).record(evidence("one", "duplicate-match"))
    for ref in ("failure", "duplicate-match"):
        with pytest.raises(RuntimeFailure):
            failed.challenge("one", ref, "Review requested", NOW)
    assert failed.report(NOW).verdict == "FAIL"


def test_mixed_mandatory_failure_and_pass_cannot_skip_exploration():
    failed = PLAN.record(evidence("one", "first", "FAIL", refs=("first", "repeat")))
    mixed = failed.record(evidence("two", "second"))
    assert mixed.next(NOW).stage == mixed.review(NOW).stage == "explore"
    with pytest.raises(RuntimeFailure) as error:
        mixed.skip_exploration("No additional risk", NOW)
    assert error.value.code == "EXPLORATION_NOT_READY"
    assert mixed.report(NOW, stop="INVESTIGATION_BLOCKED").verdict == "FAIL"
    explored = mixed.explore("Does a separate reader agree?", evidence("two", "probe"), NOW)
    assert explored.next(NOW).stage == "audit" and explored.review(NOW).stage == "report"
    assert explored.report(NOW).verdict == "FAIL"


@pytest.mark.parametrize("prior", [False, True])
def test_inconclusive_adjacent_observation_cannot_close_a_passing_feature(prior):
    optional = TARGETS[1].model_copy(update={"mandatory": False})
    plan = PLAN.model_copy(update={"targets": (TARGETS[0], optional)})
    ready = plan.record(evidence("one", "first"))
    conflict = evidence("two", "risk", "INCONCLUSIVE", scope=plan.scope("two"))
    if prior:
        ready = ready.record(conflict.model_copy(update={"refs": ("prior",), "observed_at": EARLY}))
    checked = ready.explore("Does the other channel agree?", conflict, NOW)
    assert checked.next(NOW).stage == "audit"
    assert checked.review(NOW).targets == ("two",)
    assert checked.report(NOW).verdict == "INCONCLUSIVE"
    with pytest.raises(RuntimeFailure):
        ready.record(conflict).skip_exploration("No additional risk", NOW)


def test_challenging_a_prerequisite_does_not_erase_a_dependent_failure():
    second = TARGETS[1].model_copy(update={"prerequisites": ("one",)})
    plan = PLAN.model_copy(update={"targets": (TARGETS[0], second)})
    failed = evidence(
        "two", "bad", "FAIL", refs=("bad", "repeat"), scope=plan.scope("two"), observed_at="2026-03-16T00:00:11Z"
    )
    original = plan.record(evidence("one", "first")).record(failed)
    at = "2026-03-16T00:00:12Z"
    assert original.report(at).verdict == "FAIL"
    challenged = original.challenge("one", "first", "The setup reader used an outdated replica.", at)
    assert challenged.retired == ("first",)
    pending = challenged.report(at)
    assert pending.verdict == "INCONCLUSIVE" and challenged.next(at).targets == ("one",)
    assert pending.checks[1].evidence == failed and pending.checks[1].reason == "UNMET_DEPENDENCY"
    assert pending.history == original.facts
    assert "Historical FAIL" in pending.text() and "[bad, repeat]" in pending.text()
    assert "Requires a current pass for one" in pending.text()
    with pytest.raises(RuntimeFailure):
        challenged.skip_exploration("No additional risk", at)
    for audit in (original, challenged):
        ready = audit.record(evidence("one", "new", observed_at="2026-03-16T00:00:13Z"))
        later = "2026-03-16T00:00:14Z"
        check = evidence("two", "new-match", observed_at=later, scope=plan.scope("two"))
        checked = ready.explore("Does a separate reader agree?", check, later)
        report = checked.report(later)
        assert report.verdict == "INCONCLUSIVE" and report.next.targets == ("two",)
        assert report.checks[1].evidence == failed and report.checks[1].reason == "UNMET_DEPENDENCY"
        assert report.checks[1].redundant == ("new-match",)


def test_challenged_optional_probe_reopens_exploration_without_making_the_probe_mandatory():
    optional = TARGETS[1].model_copy(update={"mandatory": False})
    plan = PLAN.model_copy(update={"targets": (TARGETS[0], optional)})
    ready = plan.record(evidence("one", "first"))
    fact = evidence("two", "adjacent", scope=plan.scope("two"))
    done = ready.explore("Does another reader agree?", fact, NOW)
    assert done.report(NOW).verdict == "PASS"
    reopened = done.challenge("two", "adjacent", "The other reader reused a cache.", NOW)
    assert reopened.exploration is None and reopened.required_checks == {"one"}
    assert reopened.next(NOW).stage == reopened.review(NOW).stage == "explore"
    assert reopened.report(NOW).verdict == "INCONCLUSIVE"
    assert reopened.explore("Replay?", fact, NOW) is reopened
    skipped = reopened.skip_exploration("No other independent reader is authorized.", NOW)
    assert skipped.next(NOW).stage == "audit" and skipped.report(NOW).verdict == "PASS"


def test_an_unrelated_optional_observation_does_not_override_a_completed_investigation():
    optional = TARGETS[1].model_copy(update={"mandatory": False})
    plan = PLAN.model_copy(update={"targets": (TARGETS[0], optional)})
    checked = plan.record(evidence("one", "first")).explore("Can the seat change?", evidence("one", "probe"), NOW)
    unrelated = evidence("two", "other", "INCONCLUSIVE", scope=plan.scope("two"))
    assert checked.record(unrelated).report(NOW).verdict == "PASS"


@pytest.mark.parametrize("verdict", ["INCONCLUSIVE", "PASS"])
def test_repeat_probe_keeps_the_open_dispute_on_its_own_check(verdict):
    other = TARGETS[1].model_copy(update={"check": "other", "mandatory": False})
    probe = TARGETS[1].model_copy(update={"mandatory": False})
    plan = PLAN.model_copy(update={"targets": (TARGETS[0], probe, other)})
    ready = plan.record(evidence("one", "first"))
    unrelated = evidence("other", "independent", "INCONCLUSIVE", scope=plan.scope("other"))
    ready = ready.record(unrelated)
    conflict = evidence("two", "prior", "INCONCLUSIVE", scope=plan.scope("two"), observed_at=EARLY)
    first = ready.explore("Can another reader reserve the seat?", conflict, NOW)
    repeat = evidence("two", "second-reader", verdict, scope=plan.scope("two"))
    checked = first.explore("Does a third reader agree?", repeat, NOW)
    report = Audit.model_validate_json(checked.model_dump_json()).report(NOW)
    assert report.verdict == "INCONCLUSIVE" and report.next.stage == "design"
    assert report.next.targets == ("two",)
    assert report.checks[1].evidence == conflict and report.history[-1] == repeat
    assert report.checks[0] == ready.report(NOW).checks[0]
    assert report.checks[2] == ready.report(NOW).checks[2]
    independent = ready.explore("Does the primary reader agree?", evidence("one", "separate"), NOW)
    assert independent.report(NOW).verdict == "PASS"


@pytest.mark.parametrize("destination", ["one", "two", "other"])
def test_open_probe_cannot_be_replaced_but_independent_readings_can_continue(destination):
    probe = TARGETS[1].model_copy(update={"mandatory": False})
    other = probe.model_copy(update={"check": "other", "subject": "seat-other"})
    plan = PLAN.model_copy(update={"targets": (TARGETS[0], probe, other)})
    ready = plan.record(evidence("one", "initial"))
    conflict = evidence("two", "dispute", "INCONCLUSIVE", scope=plan.scope("two"))
    pending = ready.explore("Does the other channel agree?", conflict, NOW)
    new = evidence(destination, "match", scope=plan.scope(destination))
    if destination == "two":
        pending = pending.explore("Will another session agree?", new, NOW)
    else:
        with pytest.raises(RuntimeFailure) as error:
            pending.explore("Is another channel available?", new, NOW)
        assert error.value.code == "UNRESOLVED_EXPLORATION"
        assert pending.facts == (*ready.facts, conflict)
        pending = pending.record(new)
    assert pending.facts[-1] == new
    assert pending.next(NOW).stage == "audit"
    assert pending.review(NOW).stage == "design" and pending.review(NOW).targets == ("two",)
    assert pending.report(NOW).verdict == "INCONCLUSIVE"
    with pytest.raises(RuntimeFailure):
        pending.skip_exploration("No additional risk", NOW)


def test_another_probe_is_allowed_after_rechecking_the_disputed_binding():
    probe = TARGETS[1].model_copy(update={"mandatory": False})
    plan = PLAN.model_copy(update={"targets": (TARGETS[0], probe)})
    ready = plan.record(evidence("one", "initial"))
    conflict = evidence("two", "dispute", "INCONCLUSIVE", scope=plan.scope("two"))
    pending = ready.explore("Does the cached preview agree?", conflict, NOW)
    match = evidence("two", "match", scope=plan.scope("two"))
    repeated = pending.explore("Can another session reproduce this?", match, NOW)
    followup = evidence("one", "another-session")
    with pytest.raises(RuntimeFailure):
        repeated.explore("Can the first channel change?", followup, NOW)
    direct = probe.model_copy(update={"binding": digest("uncached-reader")})
    revised = repeated.revised(plan.model_copy(update={"targets": (TARGETS[0], direct)}))
    assert revised.report(NOW).verdict == "INCONCLUSIVE" and revised.exploration is None
    assert revised.next(NOW).stage == "explore" and revised.report(NOW).checks[1].evidence is None
    skipped = revised.skip_exploration("The new reader is unavailable in this run.", NOW)
    assert skipped.next(NOW).stage == "audit" and skipped.report(NOW).verdict == "PASS"
    confirmed = revised.record(evidence("two", "direct", scope=revised.scope("two")))
    assert confirmed.report(NOW).checks[1].verdict == "PASS"
    assert confirmed.report(NOW).verdict == "INCONCLUSIVE" and confirmed.next(NOW).stage == "explore"
    done = confirmed.explore("Can the first channel change?", followup, NOW)
    assert done.next(NOW).stage == "audit" and done.review(NOW).stage == "report"
    assert done.report(NOW).verdict == "PASS"


def test_open_optional_probe_allows_new_independent_work_without_losing_the_dispute():
    probe = TARGETS[1].model_copy(update={"mandatory": False})
    plan = PLAN.model_copy(update={"targets": (TARGETS[0], probe)})
    ready = plan.record(evidence("one", "first"))
    conflict = evidence("two", "dispute", "INCONCLUSIVE", scope=plan.scope("two"))
    pending = ready.explore("Does a separate reader agree?", conflict, NOW)
    repeated = pending.record(evidence("two", "match", scope=plan.scope("two")))
    other = TARGETS[1].model_copy(update={"check": "other", "subject": "seat-other"})
    expanded = repeated.revised(plan.model_copy(update={"targets": (*plan.targets, other)}))
    assert expanded.next(NOW).stage == "execute" and expanded.next(NOW).targets == ("other",)
    done = expanded.record(evidence("other", "independent", scope=expanded.scope("other")))
    assert done.next(NOW).stage == "audit"
    report = done.report(NOW)
    assert report.next.stage == "design" and report.next.targets == ("two",)
    assert report.verdict == "INCONCLUSIVE" and report.checks[2].verdict == "PASS"
    assert report.checks[1].evidence == conflict and report.checks[1].redundant == ("match",)


@pytest.mark.parametrize("change", ["expired", "removed", "unverified"])
def test_exploration_needs_a_current_witness_or_an_eligible_skip(change):
    probe = TARGETS[1].model_copy(update={"mandatory": False})
    plan = PLAN.model_copy(update={"targets": (TARGETS[0], probe)})
    ready = plan.record(evidence("one", "first", observed_at=EARLY))
    extra = evidence("two", "adjacent", scope=plan.scope("two"), observed_at=EARLY, valid_until=NOW)
    done = ready.explore("Does the other reader agree?", extra, EARLY)
    assert done.report(EARLY).verdict == "PASS"
    at = EARLY
    if change == "expired":
        at = NOW
    elif change == "removed":
        done = done.revised(plan.model_copy(update={"targets": TARGETS[:1]}))
        assert done.exploration is None
    else:
        done = done.model_copy(update={"exploration": "Unverified observation [unknown]"})
    report = done.report(at)
    assert report.verdict == "INCONCLUSIVE" and report.exploration is None
    assert report.checks[0].evidence == ready.facts[0]
    assert done.next(at).stage == done.review(at).stage == "explore"
    skipped = done.skip_exploration("This fixture has no other independent reader.", at)
    assert skipped.next(at).stage == "audit" and skipped.report(at).verdict == "PASS"
