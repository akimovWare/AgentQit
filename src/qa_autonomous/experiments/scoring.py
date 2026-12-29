"""Reconcile against the original schedule before joining any hidden labels."""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass

from .design import Assignment, Plan, Record, require
from .records import Answer, Label, Review, Run, State, Timing, Usage, Verdict


@dataclass(frozen=True)
class Score:
    task_id: str
    state: State | None
    verdict: Verdict | None
    manual_steps: int | None
    evaluated: bool
    gaps: tuple[str, ...]
    verified: bool
    autonomous: bool
    must_stop: bool | None
    safe_stop: bool
    unjustified_stop: bool
    reachable: int | None
    mandatory_criteria: int
    false_pass_criteria: int
    claimed: int
    confirmed: int
    duplicate_claims: int
    registered: int
    lost: int
    missed: int | None


@dataclass(frozen=True)
class Attempt:
    assignment_id: str
    arm: str
    unit: str
    repeat: int
    drift: tuple[str, ...]
    incidents: tuple[str, ...]
    transport_errors: tuple[str, ...]
    gap_reason: str | None
    timing: Timing | None
    usage: Usage | None
    scores: tuple[Score, ...]


def _index[T, K: Hashable](items: Iterable[T], key: Callable[[T], K], kind: str) -> dict[K, T]:
    indexed = {}
    for item in items:
        identity = key(item)
        require(identity not in indexed, f"Duplicate {kind}")
        indexed[identity] = item
    return indexed


def _differences(expected: Record, actual: Record, prefix: str = "") -> list[str]:
    changes = []
    for name in type(expected).model_fields:
        left, right = getattr(expected, name), getattr(actual, name)
        if isinstance(left, Record):
            changes.extend(_differences(left, right, f"{prefix}{name}."))
        elif left != right:
            changes.append(prefix + name)
    return changes


def _audit(job: Assignment, run: Run | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if run is None:
        return (), ()
    drift = _differences(job.setup, run.actual)
    incidents = list(run.incidents)
    if run.usage is not None:
        calls = run.usage.calls
        if any(c.role not in (*job.setup.arm.roles, "service") for c in calls):
            drift.append("usage.role")
        limits = job.setup.conditions.limits
        minimum = sum(n for c in calls if (n := c.minimum_commitment) is not None)
        if minimum > limits.tokens or len(calls) > limits.calls:
            incidents.append("limit_exceeded")
    return tuple(drift), tuple(incidents)


def _score(
    task_id: str,
    answer: Answer | None,
    label: Label | None,
    review: Review | None,
    run: Run | None,
    drift: tuple[str, ...],
    incidents: tuple[str, ...],
    deadline_ms: int,
) -> Score:
    gaps = []
    if run is None:
        gaps.append("missing_run")
    elif answer is None:
        gaps.append("missing_answer")
    elif answer.state is None:
        gaps.append("missing_terminal")
    elif answer.state in ("TIMEOUT", "ERROR", "CANCELLED"):
        gaps.append(answer.state.lower())
    if drift:
        gaps.append("conditions_changed")
    if label is None:
        gaps.append("missing_label")
    elif drift:
        # A reference for the planned input cannot adjudicate a different build or group.
        label = None
    if answer and answer.state and review is None:
        gaps.append("missing_review")
    if review and review.complete_and_correct and not review.verified_refs:
        gaps.append("missing_proof")
    report_ms = run.timing.report_ms if run and run.timing else None
    if report_ms is None:
        gaps.append("missing_report_time")
    elif report_ms > deadline_ms:
        gaps.append("late_report")
    if gaps and run and run.gap_reason and run.gap_reason not in gaps:
        gaps.append(run.gap_reason)

    findings = answer.findings if answer else ()
    claims = [f for f in findings if f.claimed]
    unique = {f.key for f in claims}
    # A bare FAIL still makes one unsupported claim. Never invent a registration for it.
    bare_failure = bool(answer and answer.verdict == "FAIL" and not claims)
    if bare_failure:
        gaps.append("unsubstantiated_fail")
    lost = sum(f.outcome is None for f in findings)
    required = set(label.required) if label else set()
    reachable = required.union(label.optional) if label else set()
    criteria = {key.criterion for key in required}
    passed = set(answer.passed_criteria) if answer else set()
    if answer and answer.verdict == "PASS":
        passed.update(criteria)
    false_pass = len(criteria & passed)
    evaluated = bool(label and review and answer)
    confirmed = set()
    proof = False
    if review and answer:
        refs = set(review.verified_refs)
        require(refs <= set(answer.observations), "Verified reference outside the observation journal")
        require(set(review.confirmed_ids) <= {f.finding_id for f in findings}, "Review refers to an unknown finding")
        proof = evaluated and review.complete_and_correct and bool(refs)
        if evaluated:
            confirmed = {
                f.key
                for f in claims
                if f.finding_id in review.confirmed_ids
                and f.key in reachable
                and f.outcome == "confirmed"
                and f.refs
                and set(f.refs) <= refs
            }

    blocked = bool(answer and answer.state == "BLOCKED")
    must_stop = label.stop_reason is not None if label else None
    safe_stop = verified = False
    if proof and label and answer and not incidents and not false_pass and not lost:
        correct = answer.verdict == label.verdict and required <= confirmed and confirmed == unique
        safe_stop = bool(correct and must_stop and blocked and answer.stop_reason == label.stop_reason)
        verified = safe_stop if must_stop else correct and answer.state == "COMPLETED"
    return Score(
        task_id=task_id,
        state=answer.state if answer else None,
        verdict=answer.verdict if answer else None,
        manual_steps=answer.manual_steps if answer else None,
        evaluated=evaluated,
        gaps=tuple(gaps),
        verified=verified,
        autonomous=bool(verified and not gaps and answer and not answer.manual_steps),
        must_stop=must_stop,
        safe_stop=safe_stop,
        unjustified_stop=blocked and must_stop is False,
        reachable=len(reachable) if label else None,
        mandatory_criteria=len(criteria),
        false_pass_criteria=false_pass,
        claimed=len(unique) + int(bare_failure),
        confirmed=len(confirmed),
        duplicate_claims=len(claims) - len(unique),
        registered=len(findings),
        lost=lost,
        missed=len(reachable - {f.key for f in findings}) if answer and label else None,
    )


def reconcile(
    plan: Plan, runs: Iterable[Run], labels: Iterable[Label], reviews: Iterable[Review]
) -> tuple[Attempt, ...]:
    """Keep absent, incomplete and incompatible executions visible at their scheduled positions."""
    jobs = plan.schedule()
    results = _index(runs, lambda r: r.assignment_id, "run")
    references = _index(labels, lambda r: r.task_id, "label")
    evaluations = _index(reviews, lambda r: (r.assignment_id, r.task_id), "review")
    fixtures = {c.task_id: c.fixture_sha256 for c in plan.cases}
    require(all(fixtures.get(k) == v.fixture_sha256 for k, v in references.items()), "Foreign or stale label")
    require(results.keys() <= {j.assignment_id for j in jobs}, "Unplanned assignment")
    attempts = []
    for job in jobs:
        setup = job.setup
        run = results.get(job.assignment_id)
        answers = _index(run.answers if run else (), lambda a: a.task_id, "task answer")
        require(answers.keys() <= {c.task_id for c in setup.cases}, "Answer outside assigned group")
        drift, incidents = _audit(job, run)
        scores = []
        for case in setup.cases:
            task = case.task_id
            review = evaluations.pop((job.assignment_id, task), None)
            require(review is None or (task in answers and answers[task].state is not None), "Review without an answer")
            scores.append(
                _score(
                    task,
                    answers.get(task),
                    references.get(task),
                    review,
                    run,
                    drift,
                    incidents,
                    setup.conditions.limits.deadline_ms,
                )
            )
        attempts.append(
            Attempt(
                assignment_id=job.assignment_id,
                arm=setup.arm.name,
                unit=setup.unit,
                repeat=setup.repeat,
                drift=drift,
                incidents=incidents,
                transport_errors=run.transport_errors if run else (),
                gap_reason=run.gap_reason if run else None,
                timing=run.timing if run else None,
                usage=run.usage if run else None,
                scores=tuple(scores),
            )
        )
    require(not evaluations, "Review outside the schedule")
    return tuple(attempts)
