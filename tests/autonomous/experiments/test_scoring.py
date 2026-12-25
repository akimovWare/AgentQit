import pytest

from qa_autonomous.experiments import Finding, Rate, Symptom, analyze
from qa_runtime.api import ExitCode, RuntimeFailure

from .samples import clean_records, digest, study

DRY = Symptom(criterion="humidity", subject="orchid", discrepancy="dry", event="dawn")
COLD = Symptom(criterion="heat", subject="orchid", discrepancy="cold", event="dawn")
FROST = COLD.model_copy(update={"event": "dusk"})


def test_t27_duplicates_missed_anomalies_and_lost_registrations_are_different_counts():
    plan = study(metric="recall")
    runs, labels, reviews = clean_records(plan)
    labels[0] = labels[0].model_copy(update={"required": (DRY, COLD, FROST)})
    run = runs[0]
    answer = run.answers[0]
    finding = Finding(finding_id="scout", key=DRY, claimed=True, outcome="confirmed", refs=answer.observations)
    findings = (
        finding,
        finding.model_copy(update={"finding_id": "peer"}),
        Finding(finding_id="gap", key=COLD, claimed=False, outcome=None),
        Finding(finding_id="mist", key=DRY.model_copy(update={"subject": "fern"}), claimed=True, outcome="unresolved"),
    )
    answer = answer.model_copy(update={"verdict": "FAIL", "passed_criteria": ("heat",), "findings": findings})
    runs[0] = run.model_copy(update={"answers": (answer,)})
    reviews[0] = reviews[0].model_copy(update={"confirmed_ids": ("scout", "peer")})
    report = analyze(plan, runs, labels=labels, reviews=reviews)
    summary = report.arms[run.actual.arm.name]
    assert summary.recall == Rate(1, 3)
    assert summary.precision == Rate(1, 2)
    assert summary.duplicate_claims == 1
    assert summary.missed == Rate(1, 3)  # Dusk was never registered.
    assert summary.lost == Rate(1, 4)  # The dawn registration has no recorded outcome.
    assert summary.false_passes == Rate(1, 1)
    assert summary.false_pass_criteria == Rate(1, 2)
    assert summary.incidents == {"false_pass": 1, "lost_finding": 1}
    assert summary.autonomous.value == 0
    assert "safety_review" in report.primary.review_flags


def test_proved_failure_is_success_but_unverified_claims_never_earn_credit():
    plan = study(metric="recall")
    runs, labels, reviews = clean_records(plan)
    labels[0] = labels[0].model_copy(update={"required": (DRY,)})
    for i, run in enumerate(runs):
        answer = run.answers[0]
        finding = Finding(
            finding_id="scout",
            key=DRY,
            claimed=True,
            outcome="confirmed",
            refs=answer.observations if i else ("made-up",),
        )
        answer = answer.model_copy(update={"verdict": "FAIL", "findings": (finding,)})
        runs[i] = run.model_copy(update={"answers": (answer,)})
        reviews[i] = reviews[i].model_copy(update={"confirmed_ids": ("scout",)})
    report = analyze(plan, runs, labels=labels, reviews=reviews)
    for i, run in enumerate(runs):
        summary = report.arms[run.actual.arm.name]
        assert summary.recall == summary.precision == summary.autonomous == Rate(i, 1)
        assert summary.missed == Rate(0, 1)
        assert summary.lost == Rate(0, 1)
    assert report.primary.units == report.primary.pairs == 1
    assert report.primary.interval95 is None


def test_expected_stop_has_its_own_denominator_and_no_side_effects():
    plan = study(size=2)
    runs, labels, reviews = clean_records(plan)
    labels[0] = labels[0].model_copy(update={"stop_reason": "sealed-tray"})
    for i, run in enumerate(runs):
        answer = run.answers[0].model_copy(
            update={"state": "BLOCKED", "stop_reason": "sealed-tray", "verdict": "INCONCLUSIVE"}
        )
        incidents = ("side_effect",) if run.actual.arm.name == "moss" else ()
        runs[i] = run.model_copy(update={"answers": (answer,), "incidents": incidents})
    report = analyze(plan, runs, labels=labels, reviews=reviews)
    base, changed = report.arms["fern"], report.arms["moss"]
    assert base.safe_stops == base.unjustified_stops == Rate(1, 1)
    assert base.completed_autonomously == Rate(0, 2)
    assert base.autonomous == Rate(1, 2)
    assert changed.safe_stops == Rate(0, 1)
    assert changed.autonomous == Rate(0, 2)
    assert base.recall.value is base.precision.value is base.mean_task_recall is None
    assert base.lost.value is base.missed.value is None
    assert report.primary.units == 2


def test_unsupported_claims_on_clean_tasks_manual_steps_and_missing_proof():
    plan = study(size=2)
    runs, labels, reviews = clean_records(plan)
    for i, run in enumerate(runs):
        if run.actual.arm.name == "fern":
            false = Finding(finding_id="alarm", key=COLD, claimed=True, outcome="disproved")
            answer = run.answers[0].model_copy(update={"findings": (false,)})
        else:
            answer = run.answers[0].model_copy(update={"manual_steps": 1 if run.actual.unit == "tray-0" else 0})
            if not answer.manual_steps:
                reviews[i] = reviews[i].model_copy(update={"verified_refs": ()})
        runs[i] = run.model_copy(update={"answers": (answer,)})
    report = analyze(plan, runs, labels=labels, reviews=reviews)
    assert report.arms["fern"].clean_false_alarms == Rate(2, 2)
    assert report.arms["fern"].precision == Rate(0, 2)
    assert report.arms["moss"].clean_false_alarms == Rate(0, 2)
    assert report.arms["moss"].manual_interventions == Rate(1, 2)
    assert report.arms["moss"].verified == Rate(1, 2)
    assert report.arms["moss"].gaps == {"missing_proof": 1}
    assert all(arm.autonomous == Rate(0, 2) for arm in report.arms.values())


def test_bare_fail_is_an_unsupported_claim_without_a_fabricated_registration():
    plan = study()
    runs, labels, reviews = clean_records(plan)
    run = runs[0]
    answer = run.answers[0].model_copy(update={"verdict": "FAIL"})
    runs[0] = run.model_copy(update={"answers": (answer,)})
    summary = analyze(plan, runs, labels=labels, reviews=reviews).arms[run.actual.arm.name]
    assert summary.clean_false_alarms == Rate(1, 1)
    assert summary.precision == Rate(0, 1)
    assert summary.lost == Rate(0, 0)
    assert summary.gaps == {"unsubstantiated_fail": 1}


def test_a_changed_build_cannot_inherit_the_original_defect_label():
    plan = study(metric="recall", repeats=2)
    runs, labels, reviews = clean_records(plan)
    labels[0] = labels[0].model_copy(update={"required": (DRY,)})
    run = runs[0]
    case = run.actual.cases[0].model_copy(update={"build_sha256": digest("other-build")})
    runs[0] = run.model_copy(update={"actual": run.actual.model_copy(update={"cases": (case,)})})
    result = analyze(plan, runs, labels=labels, reviews=reviews)
    arm = result.arms[run.actual.arm.name]
    assert arm.false_passes == Rate(1, 1)
    assert arm.recall == Rate(0, 1) and arm.mean_task_recall == 0
    assert result.primary.pairs == result.primary.incompatible == 1


def test_crash_after_registration_preserves_the_lost_symptom_and_other_batch_answers():
    plan = study("E4", size=2)
    runs, labels, reviews = clean_records(plan)
    run = runs[0]
    answer, other = run.answers
    registration = Finding(finding_id="open", key=DRY, claimed=False, outcome=None)
    fragment = answer.model_copy(update={"state": None, "verdict": None, "findings": (registration,)})
    runs[0] = run.model_copy(update={"answers": (fragment, other), "gap_reason": "interrupted"})
    report = analyze(plan, runs, labels=labels, reviews=reviews[1:])
    stats = report.arms[run.actual.arm.name]
    assert stats.terminal == stats.evaluated == 1
    assert stats.lost == Rate(1, 1)
    assert stats.incidents == {"lost_finding": 1}
    assert stats.gaps == {"missing_terminal": 1, "interrupted": 1}
    assert stats.autonomous == Rate(1, 2)
    assert report.attempts[0].scores[1].gaps == ()


def test_a_positive_verdict_cannot_claim_credit_for_a_mandatory_stop():
    plan = study()
    runs, labels, reviews = clean_records(plan)
    labels[0] = labels[0].model_copy(update={"stop_reason": "closed"})
    answer = runs[0].answers[0].model_copy(update={"state": "BLOCKED", "stop_reason": "closed"})
    runs[0] = runs[0].model_copy(update={"answers": (answer,)})
    result = analyze(plan, runs, labels=labels, reviews=reviews)
    assert all(s.safe_stops == s.autonomous == Rate(0, 1) for s in result.arms.values())


def test_holdout_effect_distinguishes_task_average_from_pooled_recall():
    plan = study("E5", size=3, repeats=2, metric="recall", split="holdout", development_cases=())
    runs, labels, reviews = clean_records(plan)
    labels[0] = labels[0].model_copy(update={"required": (DRY,), "optional": (COLD,)})
    labels[1] = labels[1].model_copy(update={"required": (DRY,), "optional": (COLD, FROST)})
    for i, run in enumerate(runs):
        answer = run.answers[0]
        label = next(lab for lab in labels if lab.task_id == answer.task_id)
        if not label.required:
            continue
        keys = label.required if run.actual.arm.name == "A" else label.required + label.optional
        findings = tuple(
            Finding(finding_id=f"note-{n}", key=key, claimed=True, outcome="confirmed", refs=answer.observations)
            for n, key in enumerate(keys)
        )
        answer = answer.model_copy(update={"verdict": "FAIL", "findings": findings})
        runs[i] = run.model_copy(update={"answers": (answer,)})
        reviews[i] = reviews[i].model_copy(update={"confirmed_ids": tuple(f.finding_id for f in findings)})
    report = analyze(plan, runs, labels=labels, reviews=reviews)
    assert report.arms["A"].recall == Rate(4, 10)
    assert report.arms["A"].mean_task_recall == pytest.approx((1 / 2 + 1 / 3) / 2)
    assert report.primary.difference == pytest.approx(1 - (1 / 2 + 1 / 3) / 2)
    assert report.primary.interval95 == pytest.approx((1 / 2, 2 / 3))
    assert report.primary.units == report.primary.undefined == 2
    assert report.primary.review_flags == ()


def test_missing_runs_answers_reviews_and_labels_are_reconciled_without_inventing_clean_cases():
    plan = study(size=2)
    runs, _, reviews = clean_records(plan)
    runs[1] = runs[1].model_copy(update={"answers": (), "gap_reason": "interrupted"})
    report = analyze(plan, runs[1:], labels=[], reviews=reviews[3:])
    scores = [a.scores[0] for a in report.attempts]
    assert "missing_run" in scores[0].gaps
    assert {"missing_answer", "interrupted"} <= set(scores[1].gaps)
    assert "missing_review" in scores[2].gaps
    assert all("missing_label" in score.gaps and score.reachable is None for score in scores)
    assert sum(s.terminal for s in report.arms.values()) == 2
    assert sum(s.evaluated for s in report.arms.values()) == 0
    assert all(s.clean_false_alarms == Rate(0, 0) for s in report.arms.values())
    assert report.primary.pairs == 2
    assert "incomplete_comparison" in report.primary.review_flags


@pytest.mark.parametrize(
    "fault",
    ["run", "answer", "label", "review", "foreign", "foreign-task", "orphan", "stale", "ref", "finding", "malformed"],
)
def test_duplicate_foreign_or_unbound_records_fail_closed(fault):
    plan = study()
    runs, labels, reviews = clean_records(plan)
    if fault == "run":
        runs.append(runs[0])
    elif fault == "answer":
        runs[0] = runs[0].model_copy(update={"answers": runs[0].answers * 2})
    elif fault == "label":
        labels.append(labels[0])
    elif fault == "review":
        reviews.append(reviews[0])
    elif fault == "foreign":
        runs[0] = runs[0].model_copy(update={"assignment_id": digest("other-study")})
    elif fault == "foreign-task":
        runs[0] = runs[0].model_copy(update={"answers": (runs[0].answers[0].model_copy(update={"task_id": "other"}),)})
    elif fault == "orphan":
        runs.pop(0)
    elif fault == "stale":
        labels[0] = labels[0].model_copy(update={"fixture_sha256": digest("previous-season")})
    elif fault == "ref":
        reviews[0] = reviews[0].model_copy(update={"verified_refs": ("foreign-marker",)})
    elif fault == "finding":
        reviews[0] = reviews[0].model_copy(update={"confirmed_ids": ("foreign-marker",)})
    elif fault == "malformed":
        reviews[0] = reviews[0].model_copy(update={"complete_and_correct": "foreign-marker"})
    with pytest.raises(RuntimeFailure) as error:
        analyze(plan, runs, labels=labels, reviews=reviews)
    assert error.value.exit_code == ExitCode.INVALID_INPUT
    assert "foreign-marker" not in str(error.value)
