import pytest

from qa_autonomous.experiments import Charge, Contrast, Rate, Timing, analyze
from qa_runtime.api import RuntimeFailure

from .samples import clean_records, digest, study


@pytest.mark.parametrize(
    "change",
    [
        "cases",
        "conditions.tools_sha256",
        "conditions.policy_sha256",
        "conditions.model_revision",
        "conditions.queue",
        "conditions.limits.tokens",
        "arm.prompt_sha256",
        "arm.roles",
        "position",
        "fixture_seed",
        "regime",
        "unit",
    ],
)
def test_changed_input_or_group_is_visible_and_excluded_from_the_pair(change):
    plan = study(size=2)
    runs, labels, reviews = clean_records(plan)
    run = runs[0]
    actual = run.actual
    fields = change.split(".")
    if change == "cases":
        case = actual.cases[0].model_copy(update={"fixture_sha256": digest("wet-spring")})
        actual = actual.model_copy(update={"cases": (case,)})
    elif change == "conditions.limits.tokens":
        limits = actual.conditions.limits.model_copy(update={"tokens": 501})
        actual = actual.model_copy(update={"conditions": actual.conditions.model_copy(update={"limits": limits})})
    elif len(fields) == 2:
        section, field = fields
        value = ("worker", "reviewer") if field == "roles" else digest("changed")
        actual = actual.model_copy(update={section: getattr(actual, section).model_copy(update={field: value})})
    else:
        value = {"position": 3, "unit": "other", "regime": "deadline", "fixture_seed": 13}[change]
        actual = actual.model_copy(update={change: value})
    runs[0] = run.model_copy(update={"actual": actual})
    report = analyze(plan, runs, labels=labels, reviews=reviews)
    arm = report.arms[run.actual.arm.name]
    assert arm.terminal == 2 and arm.evaluated == arm.incompatible == 1
    assert arm.gaps["conditions_changed"] == 1
    assert report.attempts[0].drift == (change,)
    assert report.primary.pairs == report.primary.incompatible == 1
    assert report.primary.units == 1
    assert report.primary.interval95 is None


def test_timeouts_missing_results_and_late_reports_keep_their_full_denominator():
    plan = study(size=4, metric="target_ms")
    runs, labels, reviews = clean_records(plan)
    for i, run in enumerate(runs):
        if run.actual.arm.name != "moss":
            continue
        if run.actual.unit == "tray-0":
            answer = run.answers[0].model_copy(update={"state": "TIMEOUT", "verdict": "INCONCLUSIVE"})
            runs[i] = run.model_copy(update={"answers": (answer,), "timing": Timing(), "transport_errors": ("busy",)})
        if run.actual.unit == "tray-1":
            runs[i] = run.model_copy(update={"timing": Timing(target_ms=1001, report_ms=1100)})
        if run.actual.unit == "tray-2":
            missing = run.assignment_id
    report = analyze(
        plan,
        [r for r in runs if r.assignment_id != missing],
        labels=labels,
        reviews=[r for r in reviews if r.assignment_id != missing],
    )
    arm = report.arms["moss"]
    assert arm.assignments == arm.tasks == 4 and arm.terminal == 3
    assert arm.autonomous == Rate(1, 4)
    assert arm.gaps == {"timeout": 1, "late_report": 1, "missing_run": 1, "missing_report_time": 2}
    time = arm.milestones["target_ms"]
    assert time.reached == Rate(1, 4) and time.censored == 3
    assert time.median_ms == time.p90_ms == 500
    assert time.restricted_mean_ms == 875
    assert report.primary.pairs == report.primary.units == 4
    assert report.primary.difference == 375
    assert report.primary.time_reduction == -0.75
    assert arm.spend.incomplete_ledgers == 1
    assert arm.spend.total_tokens is arm.spend.retained_tokens is arm.spend.micros_per_autonomous is None
    assert arm.durations_ms["queue_ms"] is None
    assert any(a.transport_errors == ("busy",) for a in report.attempts)


def test_bootstrap_averages_repeats_before_resampling_and_preserves_pairing():
    plan = study(size=2, repeats=3)
    runs, labels, reviews = clean_records(plan)
    # One task always improves, the other loses. One loss has incompatible inputs.
    for i, run in enumerate(runs):
        if (run.actual.arm.name == "moss") == (run.actual.unit == "tray-0"):
            reviews[i] = reviews[i].model_copy(update={"complete_and_correct": False})
        if run.actual.unit == "tray-0" and run.actual.repeat == 3 and run.actual.arm.name == "moss":
            runs[i] = run.model_copy(update={"actual": run.actual.model_copy(update={"position": 99})})
    result = analyze(plan, runs, labels=labels, reviews=reviews)
    diff = result.primary
    assert diff.pairs == 5 and diff.units == 2 and diff.incompatible == 1
    assert diff.difference == 0 and diff.interval95 == (-1.0, 1.0)
    assert analyze(plan, reversed(runs), labels=reversed(labels), reviews=reversed(reviews)).primary == diff
    recall = result.compare(Contrast(baseline="fern", candidate="moss", metric="recall"))
    assert not recall.primary and "exploratory" in recall.review_flags
    assert recall.undefined == 5 and recall.units == 0 and recall.difference is recall.interval95 is None


def test_batch_time_and_charges_are_counted_once_per_batch_and_quality_once_per_task():
    plan = study("E4", size=4, repeats=3, metric="target_ms", regime="deadline")
    cases = tuple(c.model_copy(update={"batch": f"bay-{i // 2}"}) for i, c in enumerate(plan.cases))
    plan = plan.model_copy(update={"cases": cases})
    runs, labels, reviews = clean_records(plan)
    for i, run in enumerate(runs):
        if run.actual.arm.name == "A2":
            runs[i] = run.model_copy(update={"timing": run.timing.model_copy(update={"target_ms": 250})})
    report = analyze(plan, runs, labels=labels, reviews=reviews)
    stats = report.arms["A2"]
    assert stats.assignments == 6 and stats.tasks == stats.terminal == stats.evaluated == 12
    assert stats.milestones["target_ms"].reached == Rate(6, 6)
    assert stats.spend.total_tokens == 60 and stats.spend.micros_per_autonomous == 50
    assert stats.durations_ms["queue_ms"] == 600
    assert report.primary.pairs == 6 and report.primary.units == 2
    assert report.primary.time_reduction == 0.5 and report.primary.reduction_interval95 == (0.5, 0.5)
    assert report.primary.interval95 == (-250.0, -250.0)
    quality = report.compare(Contrast(baseline="C", candidate="E", metric="autonomous"))
    assert quality.pairs == 12 and quality.units == 4 and quality.interval95 == (0.0, 0.0)


def test_preselected_repeat_is_distinct_from_stability_and_is_never_best_of_three():
    plan = study(size=20, repeats=3, scored_repeat=2)
    runs, labels, reviews = clean_records(plan)
    for i, run in enumerate(runs):
        if run.actual.repeat == 2 and run.actual.unit in {"tray-1", "tray-3", "tray-5", "tray-7"}:
            reviews[i] = reviews[i].model_copy(update={"complete_and_correct": False})
        if run.actual.repeat == 3 and run.actual.unit == "tray-0":
            reviews[i] = reviews[i].model_copy(update={"complete_and_correct": False})
    arm = analyze(plan, runs, labels=labels, reviews=reviews).arms["fern"]
    assert arm.autonomous == Rate(55, 60)
    assert arm.stable == Rate(15, 20)
    assert arm.selected == Rate(16, 20)
    assert arm.selected.wilson95() == pytest.approx((0.584, 0.919), abs=0.001)
    assert Rate(0, 10).zero_event_upper95() == pytest.approx(0.259, abs=0.001)
    assert Rate(0, 59).zero_event_upper95() < 0.05 < Rate(0, 58).zero_event_upper95()
    assert Rate(0, 0).wilson95() is Rate(1, 5).zero_event_upper95() is None


def test_unknown_receipts_retain_reservations_and_suppress_unreliable_prices():
    plan = study(size=2)
    runs, labels, reviews = clean_records(plan)
    run = runs[0]
    missing = Charge(
        call_id="lost", role="worker", purpose="retry", input_tokens=8, output_tokens=None, reserved_tokens=75
    )
    usage = run.usage.model_copy(update={"calls": (*run.usage.calls, missing)})
    runs[0] = run.model_copy(update={"usage": usage})
    report = analyze(plan, runs, labels=labels, reviews=reviews)
    partial = report.arms[run.actual.arm.name].spend
    assert partial.input_tokens == 22 and partial.output_tokens is partial.total_tokens is None
    assert partial.unmetered_calls == 1 and partial.retained_tokens == 75
    assert partial.tokens_by_role == {"worker": None}
    assert partial.tokens_by_purpose == {"work": 20, "retry": None}
    assert partial.total_micros is partial.micros_per_autonomous is partial.unit is None
    assert partial.cpu_ms == 100 and partial.memory_mib_ms == 400
    complete = report.arms[runs[1].actual.arm.name].spend
    assert complete.total_micros == 200 and complete.micros_per_autonomous == 100
    assert complete.total_tokens == 20 and complete.retained_tokens == 0 and complete.unit == "credit"


def test_failures_still_cost_money_and_units_cannot_be_mixed():
    plan = study(repeats=2)
    runs, labels, reviews = clean_records(plan)
    for i, run in enumerate(runs):
        if run.actual.repeat == 2 or run.actual.arm.name == "fern":
            reviews[i] = reviews[i].model_copy(update={"complete_and_correct": False})
    report = analyze(plan, runs, labels=labels, reviews=reviews)
    assert report.arms["fern"].spend.micros_per_autonomous is None
    assert report.arms["moss"].spend.micros_per_autonomous == 200
    run = runs[0]
    cost = run.usage.cost.model_copy(update={"unit": "other"})
    runs[0] = run.model_copy(update={"usage": run.usage.model_copy(update={"cost": cost})})
    changed = analyze(plan, runs, labels=labels, reviews=reviews).arms[run.actual.arm.name]
    assert changed.spend.total_micros is changed.spend.unit is None


def test_alias_only_unknown_usage_and_unplanned_model_reviewer_are_visible():
    conditions = study().conditions.model_copy(update={"model_revision": None, "source": "analysis"})
    plan = study("E5", conditions=conditions)
    runs, labels, reviews = clean_records(plan)
    for i, run in enumerate(runs):
        if run.actual.arm.name == "A":
            runs[i] = run.model_copy(update={"usage": None})
        if run.actual.arm.name == "A2":
            call = run.usage.calls[0].model_copy(update={"role": "extra-reviewer"})
            runs[i] = run.model_copy(update={"usage": run.usage.model_copy(update={"calls": (call,)})})
    report = analyze(plan, runs, labels=labels, reviews=reviews)
    assert {"incomplete_usage", "incomplete_comparison", "alias_and_period_only"} <= set(report.primary.review_flags)
    assert report.primary.incompatible == 1 and report.primary.pairs == 0
    assert report.arms["A"].spend.total_tokens is None
    assert report.arms["A2"].incompatible == 1
    assert any("usage.role" in a.drift for a in report.attempts)


def test_shared_budget_includes_service_reconciliation_and_overrun():
    plan = study("E5")
    runs, labels, reviews = clean_records(plan)
    i = next(i for i, r in enumerate(runs) if r.actual.arm.name == "D")
    run = runs[i]
    retry = Charge(call_id="retry", role="worker-1", purpose="retry", input_tokens=200, output_tokens=20)
    close = Charge(call_id="close", role="service", purpose="reconciliation", input_tokens=200, output_tokens=80)
    usage = run.usage.model_copy(update={"calls": (*run.usage.calls, retry, close)})
    runs[i] = run.model_copy(update={"usage": usage})
    summary = analyze(plan, runs, labels=labels, reviews=reviews).arms["D"]
    assert summary.incidents == {"limit_exceeded": 1} and summary.autonomous == Rate(0, 1)
    assert summary.spend.tokens_by_role == {"coordinator": 10, "worker-1": 220, "service": 280}
    assert summary.spend.tokens_by_purpose == {"work": 10, "retry": 220, "reconciliation": 280}
    assert summary.spend.coordinator_share == 10 / 510
    assert summary.spend.retry_share == 220 / 510
    assert summary.spend.reconciliation_share == 280 / 510
    with pytest.raises(RuntimeFailure, match="Duplicate call"):
        analyze(
            plan,
            [run.model_copy(update={"usage": usage.model_copy(update={"calls": (retry, retry)})})],
            labels=labels,
            reviews=[],
        )
