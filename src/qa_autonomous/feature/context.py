"""Host-only review of the entire audit and a separately bounded projection for one QA decision."""

from dataclasses import dataclass
from datetime import datetime

from qa_autonomous.feature.audit import Report
from qa_autonomous.feature.cycle_state import Cycle
from qa_autonomous.feature.obligations import ProposalRecord
from qa_autonomous.feature.planning import Counter
from qa_autonomous.sdk.design import Gap
from qa_autonomous.sdk.messages import Id, Message, Positive, Stamp, canonical, digest, rejected
from qa_runtime.context import Window, fit_window
from qa_runtime.security import SecretRedactor
from qa_runtime.work import Fence, WorkState


class ContextPolicy(Message):
    """Resolved by the host for the current role. Omitted signal names never grant access."""

    project: Id
    build: Id
    subject: Id
    role: Id
    sources: tuple[Id, ...]
    signals: tuple[Id, ...]
    include_questions: bool
    max_units: Positive


@dataclass(frozen=True)
class Turn:
    window: Window
    gaps: tuple[Gap, ...]
    audit: Report
    fingerprint: str | None


def _remaining(cycle, record, now):
    entries = record.recording.entries
    model = record.plan.policy.model
    usage = [r.usage.total for r in entries]
    if None in usage:
        raise rejected("UNKNOWN_USAGE")
    return {
        "planning_calls": model.max_calls - len(entries),
        "planning_tokens": model.max_tokens - sum(usage),
        "reads": cycle.request.max_reads - cycle.reads,
        "reviews": cycle.request.max_reviews - cycle.reviews,
        "seconds": max(0, int((datetime.fromisoformat(cycle.deadline) - datetime.fromisoformat(now)).total_seconds())),
    }


def _scope(work, cycle, record, policy, item, fence, now):
    entry = work.submission
    profile = cycle.profile
    if (
        work.execution != cycle.run_id
        or entry.source_hash != profile.feature.ref
        or (profile.project, profile.build, profile.subject) != (policy.project, policy.build, policy.subject)
        or entry.key.project != profile.project
        or entry.key.request_id != cycle.request.request_id
        or record.plan.feature_ref != entry.source_hash
        or record.plan.policy.project != profile.project
        or cycle.request.planning_ref != digest(record)
    ):
        raise rejected("CONTEXT_SCOPE")
    card = next((c for c in work.cards if c.id == item), None)
    if not card:
        raise rejected("UNKNOWN_CARD")
    active = next((a for a in work.assignments if a.fence.item == item), None)
    if active or fence:
        stamp = datetime.fromisoformat(now).timestamp()
        if not active or active.fence != fence or active.phase == "unknown" or active.until <= stamp:
            raise rejected("STALE_WORKER")
    return card, active


def project_context(
    work: WorkState,
    cycle: Cycle,
    record: ProposalRecord,
    policy: ContextPolicy,
    *,
    item: str,
    now: Stamp,
    fence: Fence | None,
    redactor: SecretRedactor,
    counter: Counter | None,
) -> Turn:
    card, active = _scope(work, cycle, record, policy, item, fence, now)
    if now < cycle.at:
        raise rejected("CLOCK_MOVED")
    cycle.verify()
    # Run the full audit first. No model-visible fragment can authorize a verdict.
    report = (
        cycle.flow.audit.report(now, stop=cycle.reason)
        if cycle.terminal and cycle.status != "COMPLETED"
        else cycle.flow.report(now)
    )
    related = (item, *card.depends_on, *((card.parent,) if card.parent else ()))
    required = {ref for c in work.cards if c.id in related for ref in c.requirements}
    feature = cycle.profile.feature
    goals = {o.capability: o for o in feature.objectives if o.name in required}
    sources = {o.source for o in goals.values()}
    if not sources.issubset(policy.sources):
        raise rejected("RULE_WITHHELD")
    rules = [{"id": s.ref, "revision": s.revision, "text": s.excerpt} for s in feature.sources if s.ref in sources]
    samples = {digest(s): s for s in cycle.samples}
    facts = []
    values = {}
    gaps = []
    observed = set()
    for row in report.checks:
        evidence = row.evidence
        if not evidence or row.verdict == "INCONCLUSIVE" or not evidence.observed_at <= now < evidence.valid_until:
            continue
        for ref in evidence.refs:
            sample = samples[ref]
            name = sample.ticket.binding.capability
            if name not in goals:
                continue
            observed.add(name)
            if name not in policy.signals:
                gaps.append(Gap(ref=goals[name].name, reason="FIELD_WITHHELD"))
                continue
            facts.append({"ref": ref, "signal": name, "valid_until": sample.valid_until, "origin": ref == card.origin})
            if redactor.redact(sample.value) != sample.value:
                gaps.append(Gap(ref=ref, reason="FIELD_WITHHELD"))
            else:
                values[ref] = sample.value
    for name, goal in goals.items():
        if name not in observed:
            gaps.append(Gap(ref=goal.name, reason="NO_CURRENT_EVIDENCE"))
    if card.origin and card.origin not in values:
        gaps.append(Gap(ref=card.id, reason="ORIGIN_UNAVAILABLE"))
    if report.questions and not policy.include_questions:
        gaps.append(Gap(ref=card.id, reason="QUESTIONS_WITHHELD"))
    if card.origin in values:
        values = {card.origin: values[card.origin], **values}
    base = {
        "schema": "qa.context/v1",
        "role": policy.role,
        "goal": feature.key,
        "build": cycle.profile.build,
        "plan_version": work.version,
        "cycle_version": cycle.version,
        "card": {
            "id": card.id,
            "stage": card.stage,
            "state": work.state(item),
            "depends_on": card.depends_on,
            "requirements": card.requirements,
            "parent": card.parent,
        },
        "rules": rules,
        "remaining": _remaining(cycle, record, now),
        "signals": sorted(goals.keys() & set(policy.signals)),
        "reason": cycle.reason,
        "constraints": ["observe_only", "no_verdict"],
    }
    if work.available:
        base["unreserved"] = work.available.model_dump()
    if active:
        base["reserved"] = active.reserve.model_dump()
    if policy.include_questions and report.questions:
        values["questions"] = report.questions

    def omissions(omitted):
        return tuple(Gap(ref=key, reason="CONTEXT_TRUNCATED") for key in omitted)

    def render(omitted):
        data = {
            **base,
            "fields": {k: v for k, v in values.items() if k not in omitted},
            "facts": [{**f, "gap": "CONTEXT_TRUNCATED"} if f["ref"] in omitted else f for f in facts],
            "gaps": [g.model_dump(exclude_none=True) for g in gaps],
        }
        if "questions" in omitted:
            data["gaps"].append({"ref": "questions", "reason": "CONTEXT_TRUNCATED"})
        return canonical(redactor.redact(data)).decode()

    window = fit_window(fields=tuple(values), render=render, limit=policy.max_units, counter=counter)
    gaps.extend(omissions(window.omitted))
    if window.data is None:
        gaps.append(Gap(ref=card.id, reason="REQUIRED_CONTEXT_TOO_LARGE"))
    return Turn(window, tuple(gaps), report, digest(window.data) if window.data is not None else None)
