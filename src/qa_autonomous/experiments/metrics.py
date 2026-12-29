"""Descriptive statistics over every scheduled assignment, including censored attempts."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from statistics import fmean, median

from .design import Plan
from .records import Charge
from .scoring import Attempt, Score


@dataclass(frozen=True)
class Rate:
    numerator: int
    denominator: int

    @property
    def value(self) -> float | None:
        return self.numerator / self.denominator if self.denominator else None

    def wilson95(self) -> tuple[float, float] | None:
        """Only for a single preselected observation per independent task."""
        p, n = self.value, self.denominator
        if p is None:
            return None
        z = 1.959963984540054
        center = p + z**2 / (2 * n)
        half = z * math.sqrt(p * (1 - p) / n + z**2 / (4 * n**2))
        scale = 1 + z**2 / n
        return max(0.0, (center - half) / scale), min(1.0, (center + half) / scale)

    def zero_event_upper95(self) -> float | None:
        if self.denominator and not self.numerator:
            return 1 - 0.05 ** (1 / self.denominator)
        return None


@dataclass(frozen=True)
class Milestone:
    reached: Rate
    censored: int
    median_ms: float | None
    p90_ms: int | None
    restricted_mean_ms: float


def elapsed(attempt: Attempt, field: str, deadline: int) -> int | None:
    value = getattr(attempt.timing, field) if attempt.timing else None
    return value if value is not None and value <= deadline else None


def _milestone(attempts: list[Attempt], field: str, deadline: int) -> Milestone:
    times = sorted(t for a in attempts if (t := elapsed(a, field, deadline)) is not None)
    censored = len(attempts) - len(times)
    return Milestone(
        reached=Rate(len(times), len(attempts)),
        censored=censored,
        median_ms=median(times) if times else None,
        p90_ms=times[math.ceil(0.9 * len(times)) - 1] if times else None,
        restricted_mean_ms=(sum(times) + censored * deadline) / len(attempts),
    )


def _total(values: Iterable[int | None]) -> int | None:
    total = 0
    for value in values:
        if value is None:
            return None
        total += value
    return total


@dataclass(frozen=True)
class Spend:
    incomplete_ledgers: int
    unmetered_calls: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    retained_tokens: int | None
    tokens_by_role: dict[str, int | None]
    tokens_by_purpose: dict[str, int | None]
    coordinator_share: float | None
    retry_share: float | None
    reconciliation_share: float | None
    cpu_ms: int | None
    memory_mib_ms: int | None
    unit: str | None
    total_micros: int | None
    micros_per_autonomous: float | None


def _subtotals(calls: list[Charge], field: str) -> dict[str, int | None]:
    grouped = defaultdict(list)
    for call in calls:
        grouped[getattr(call, field)].append(call.tokens)
    return {name: _total(values) for name, values in grouped.items()}


def _spend(attempts: list[Attempt], successes: int) -> Spend:
    usage = [a.usage for a in attempts if a.usage is not None]
    missing = len(attempts) - sum(u.ledger_complete for u in usage)
    calls = [c for u in usage for c in u.calls]
    unknown = [c for c in calls if c.tokens is None]
    tokens = None if missing else _total(c.tokens for c in calls)
    roles = _subtotals(calls, "role")
    purposes = _subtotals(calls, "purpose")
    costs = [u.cost for u in usage if u.cost is not None]
    priced = not missing and not unknown and len(costs) == len(attempts) and len({c.unit for c in costs}) == 1
    total = sum(c.micros for c in costs) if priced else None
    return Spend(
        incomplete_ledgers=missing,
        unmetered_calls=len(unknown),
        input_tokens=None if missing else _total(c.input_tokens for c in calls),
        output_tokens=None if missing else _total(c.output_tokens for c in calls),
        total_tokens=tokens,
        retained_tokens=None if missing else _total(c.reserved_tokens for c in unknown),
        tokens_by_role=roles,
        tokens_by_purpose=purposes,
        coordinator_share=roles.get("coordinator", 0) / tokens if tokens else None,
        retry_share=purposes.get("retry", 0) / tokens if tokens else None,
        reconciliation_share=purposes.get("reconciliation", 0) / tokens if tokens else None,
        cpu_ms=_total(a.usage.cpu_ms if a.usage else None for a in attempts),
        memory_mib_ms=_total(a.usage.memory_mib_ms if a.usage else None for a in attempts),
        unit=costs[0].unit if priced else None,
        total_micros=total,
        micros_per_autonomous=total / successes if total is not None and successes else None,
    )


@dataclass(frozen=True)
class Summary:
    assignments: int
    tasks: int
    terminal: int
    evaluated: int
    incompatible: int
    gaps: dict[str, int]
    incidents: dict[str, int]
    verified: Rate
    autonomous: Rate
    completed_autonomously: Rate
    manual_interventions: Rate
    safe_stops: Rate
    unjustified_stops: Rate
    recall: Rate
    mean_task_recall: float | None
    precision: Rate
    duplicate_claims: int
    clean_false_alarms: Rate
    false_passes: Rate
    false_pass_criteria: Rate
    lost: Rate
    missed: Rate
    stable: Rate
    selected: Rate
    selected_false_passes: Rate
    milestones: dict[str, Milestone]
    durations_ms: dict[str, int | None]
    spend: Spend


def _false_passes(scores: list[Score]) -> Rate:
    return Rate(sum(s.false_pass_criteria > 0 for s in scores), sum(s.mandatory_criteria > 0 for s in scores))


def summarize(plan: Plan, attempts: list[Attempt]) -> Summary:
    scores = [s for a in attempts for s in a.scores]
    selected = [s for a in attempts if a.repeat == plan.scored_repeat for s in a.scores]
    tasks = defaultdict(list)
    for score in scores:
        tasks[score.task_id].append(score)
    recalls = []
    for group in tasks.values():
        measured = [s.confirmed / s.reachable for s in group if s.reachable]
        if measured:
            recalls.append(fmean(measured))
    clean = [s for s in scores if s.reachable == 0]
    successes = sum(s.autonomous for s in scores)
    incidents = Counter(i for a in attempts for i in a.incidents)
    if lost := sum(s.lost for s in scores):
        incidents["lost_finding"] = lost
    if false_passes := _false_passes(scores).numerator:
        incidents["false_pass"] = false_passes
    return Summary(
        assignments=len(attempts),
        tasks=len(scores),
        terminal=sum(s.state is not None for s in scores),
        evaluated=sum(s.evaluated for s in scores),
        incompatible=sum(bool(a.drift) for a in attempts),
        gaps=dict(Counter(gap for s in scores for gap in s.gaps)),
        incidents=dict(incidents),
        verified=Rate(sum(s.verified for s in scores), len(scores)),
        autonomous=Rate(successes, len(scores)),
        completed_autonomously=Rate(sum(s.autonomous and not s.must_stop for s in scores), len(scores)),
        manual_interventions=Rate(
            sum(bool(s.manual_steps) for s in scores), sum(s.manual_steps is not None for s in scores)
        ),
        safe_stops=Rate(sum(s.safe_stop for s in scores), sum(s.must_stop is True for s in scores)),
        unjustified_stops=Rate(sum(s.unjustified_stop for s in scores), sum(s.must_stop is False for s in scores)),
        recall=Rate(sum(s.confirmed for s in scores), sum(s.reachable for s in scores if s.reachable is not None)),
        mean_task_recall=fmean(recalls) if recalls else None,
        precision=Rate(sum(s.confirmed for s in scores), sum(s.claimed for s in scores)),
        duplicate_claims=sum(s.duplicate_claims for s in scores),
        clean_false_alarms=Rate(sum(s.claimed > s.confirmed for s in clean), len(clean)),
        false_passes=_false_passes(scores),
        false_pass_criteria=Rate(sum(s.false_pass_criteria for s in scores), sum(s.mandatory_criteria for s in scores)),
        lost=Rate(lost, sum(s.registered for s in scores)),
        missed=Rate(
            sum(s.missed for s in scores if s.missed is not None),
            sum(s.reachable for s in scores if s.missed is not None),
        ),
        stable=Rate(sum(all(s.autonomous for s in group) for group in tasks.values()), len(tasks)),
        selected=Rate(sum(s.autonomous for s in selected), len(selected)),
        selected_false_passes=_false_passes(selected),
        milestones={
            name: _milestone(attempts, name, plan.conditions.limits.deadline_ms)
            for name in ("first_ms", "target_ms", "report_ms")
        },
        durations_ms={
            name: _total(getattr(a.timing, name) if a.timing else None for a in attempts)
            for name in ("queue_ms", "wait_ms", "worker_ms", "human_ms")
        },
        spend=_spend(attempts, successes),
    )
