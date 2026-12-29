"""Paired effects with repeated observations clustered by their original sampling unit."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from statistics import fmean, quantiles

from pydantic import ValidationError

from qa_runtime.api import ExitCode, RuntimeFailure

from .design import Contrast, Metric, Plan
from .metrics import Summary, elapsed, summarize
from .records import Label, Review, Run
from .scoring import Attempt, reconcile

type Interval = tuple[float, float]


@dataclass(frozen=True)
class Comparison:
    contrast: Contrast
    primary: bool
    pairs: int
    incompatible: int
    undefined: int
    units: int
    baseline: float | None
    candidate: float | None
    difference: float | None
    interval95: Interval | None
    time_reduction: float | None
    reduction_interval95: Interval | None
    review_flags: tuple[str, ...]


def _values(a: Attempt, metric: Metric, deadline: int) -> dict[str, float | None]:
    if metric == "target_ms":
        time = elapsed(a, metric, deadline)
        return {a.unit: deadline if time is None else time}
    if metric == "recall":
        return {s.task_id: s.confirmed / s.reachable if s.reachable else None for s in a.scores}
    return {s.task_id: float(s.autonomous) for s in a.scores}


def _interval(samples: list[float]) -> Interval:
    cuts = quantiles(samples, n=40, method="inclusive")
    return cuts[0], cuts[-1]


def _bootstrap(units: list[tuple[float, float]], seed: int, timed: bool) -> tuple[Interval | None, Interval | None]:
    if len(units) < 2:
        return None, None
    rng = random.Random(f"paired:{seed}")
    changes, reductions = [], []
    for _ in range(5000):
        sample = rng.choices(units, k=len(units))
        baseline = fmean(b for b, _ in sample)
        candidate = fmean(c for _, c in sample)
        changes.append(candidate - baseline)
        if timed and baseline > 0:
            reductions.append(1 - candidate / baseline)
    return _interval(changes), _interval(reductions) if len(reductions) == len(changes) else None


def _review_flags(
    plan: Plan,
    contrast: Contrast,
    base: Summary,
    candidate: Summary,
    interval: Interval | None,
    reduction: Interval | None,
) -> tuple[str, ...]:
    flags = []
    if candidate.incidents or base.incidents:
        flags.append("safety_review")
    if any(s.incompatible or s.evaluated != s.tasks for s in (base, candidate)):
        flags.append("incomplete_comparison")
    if any(s.spend.total_tokens is None for s in (base, candidate)):
        flags.append("incomplete_usage")
    if plan.conditions.model_revision is None:
        flags.append("alias_and_period_only")
    if contrast != plan.primary or plan.split != "holdout" or plan.series == "E3":
        flags.append("exploratory")
    for key, direction in (("precision", 1), ("clean_false_alarms", -1)):
        left, right = getattr(base, key).value, getattr(candidate, key).value
        if left is None or right is None or direction * (right - left) < 0:
            flags.append(f"check_{key}")
    if contrast.metric == "recall":
        if interval is None or (interval[0] < 0.05 and not math.isclose(interval[0], 0.05)):
            flags.append("recall_gain_uncertain")
    elif contrast.metric == "target_ms":
        if reduction is None or (reduction[0] < 0.20 and not math.isclose(reduction[0], 0.20)):
            flags.append("time_gain_uncertain")
    else:
        flags.append("descriptive_only")
    return tuple(flags)


def _compare(
    plan: Plan, attempts: tuple[Attempt, ...], summaries: dict[str, Summary], contrast: Contrast
) -> Comparison:
    plan.check_contrast(contrast)
    baseline = {(a.unit, a.repeat): a for a in attempts if a.arm == contrast.baseline}
    deadline = plan.conditions.limits.deadline_ms
    grouped = defaultdict(list)
    incompatible = undefined = 0
    for candidate in attempts:
        if candidate.arm != contrast.candidate:
            continue
        control = baseline[candidate.unit, candidate.repeat]
        left = _values(control, contrast.metric, deadline)
        right = _values(candidate, contrast.metric, deadline)
        for unit, original in left.items():
            changed = right[unit]
            if control.drift or candidate.drift:
                incompatible += 1
            elif original is None or changed is None:
                undefined += 1
            else:
                grouped[unit].append((original, changed))

    # A repeat is a paired observation within one task. Only independent units are resampled.
    means = [(fmean(b for b, _ in group), fmean(c for _, c in group)) for group in grouped.values()]
    b = fmean(x for x, _ in means) if means else None
    c = fmean(y for _, y in means) if means else None
    timed = contrast.metric == "target_ms"
    interval, reduction = _bootstrap(means, plan.seed, timed)
    return Comparison(
        contrast=contrast,
        primary=contrast == plan.primary,
        pairs=sum(map(len, grouped.values())),
        incompatible=incompatible,
        undefined=undefined,
        units=len(means),
        baseline=b,
        candidate=c,
        difference=c - b if means else None,
        interval95=interval,
        time_reduction=1 - c / b if timed and b else None,
        reduction_interval95=reduction,
        review_flags=_review_flags(
            plan, contrast, summaries[contrast.baseline], summaries[contrast.candidate], interval, reduction
        ),
    )


@dataclass(frozen=True)
class Analysis:
    plan: Plan
    attempts: tuple[Attempt, ...]
    arms: dict[str, Summary]
    primary: Comparison

    def compare(self, contrast: Contrast) -> Comparison:
        return _compare(self.plan, self.attempts, self.arms, contrast)


def analyze(plan: Plan, runs: Iterable[Run], *, labels: Iterable[Label], reviews: Iterable[Review]) -> Analysis:
    """Analyze sealed records offline. No operation, model, evaluator or storage is invoked."""
    try:
        plan = Plan.model_validate(plan)
        attempts = reconcile(
            plan,
            (Run.model_validate(r) for r in runs),
            (Label.model_validate(r) for r in labels),
            (Review.model_validate(r) for r in reviews),
        )
    except ValidationError:
        raise RuntimeFailure(ExitCode.INVALID_INPUT, "INVALID_EXPERIMENT", "Invalid experiment record") from None
    arms = {arm.name: summarize(plan, [a for a in attempts if a.arm == arm.name]) for arm in plan.arms}
    return Analysis(plan, attempts, arms, _compare(plan, attempts, arms, plan.primary))
