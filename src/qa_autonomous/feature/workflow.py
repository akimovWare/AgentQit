"""Optional, host-owned decisions over the existing feature audit."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Iterable
from typing import Literal, Self

from qa_autonomous.feature.audit import Audit, Evidence, Report, Stage, Step
from qa_autonomous.sdk.design import Fingerprint
from qa_autonomous.sdk.messages import Count, Id, Message, Positive, Stamp, Text, UniqueJSON, digest, rejected, utc_now
from qa_runtime.errors import RuntimeFailure


class Basis(Message):
    """A host projection. Order is the original event position, eligibility is current."""

    kind: Literal["fact", "question"]
    ref: Id
    check: Id | None
    revision: Id
    order: Positive
    eligible: bool


def fresh_bases(
    events: Iterable[Basis], *, check: str | None, revision: str, after: int | None, used: Collection[str] = ()
) -> tuple[str, ...]:
    """Return unambiguous references in event order, strictly after a host decision."""
    if type(after) is not int or after < 0:
        return ()
    positions = {}
    for event in events:
        if (
            event.ref not in positions
            and event.check == check
            and event.revision == revision
            and event.eligible
            and event.order > after
            and event.ref not in used
        ):
            positions[event.ref] = event.order
        else:
            positions[event.ref] = 0
    return tuple(sorted((ref for ref, order in positions.items() if order), key=positions.__getitem__))


def fresh_basis(
    ref: str,
    events: Iterable[Basis],
    *,
    check: str | None,
    revision: str,
    after: int | None,
    used: Collection[str] = (),
) -> bool:
    """Check one reference without indexing the rest of the journal."""
    matching = (event for event in events if event.ref == ref)
    return bool(fresh_bases(matching, check=check, revision=revision, after=after, used=used))


class Proposal(UniqueJSON, Message):
    stage: Stage
    check: Id | None
    ref: Id | None = None


class Objection(Message):
    check: Id
    ref: Id
    reason: Text


class Review(UniqueJSON, Message):
    snapshot: Fingerprint
    decision: Literal["approve"] | Objection


type Auditor = Callable[[Report], Awaitable[Review | None]]


class _Discovery(Message):
    """Anchor a non-reading event between observations without copying the journal."""

    event: Basis
    scope: Fingerprint
    observations: Count
    question: Text | None = None


def _matches(prior: Evidence, fact: Evidence) -> bool:
    return prior.model_copy(update={"refs": fact.refs, "observed_at": fact.observed_at}) == fact


def _repeat(previous: Audit, current: Audit, now: Stamp) -> bool:
    """Only an ordinary read with an unchanged, uncontradicted result can keep credit."""
    added = current.facts[len(previous.facts) :]
    if not added:
        return False
    before = {r.target.check: r for r in previous.report(now).checks}
    replay = previous
    for fact in added:
        row = before.get(fact.check)
        if (
            not row
            or row.verdict != "PASS"
            or not row.evidence
            or not fact.observed_at <= now < fact.valid_until
            or not _matches(row.evidence, fact)
            or any(
                not _matches(prior, fact)
                for prior in previous.facts
                if prior.scope == fact.scope
                and prior.refs[0] not in previous.retired
                and prior.observed_at <= now < prior.valid_until
            )
        ):
            return False
        replay = replay.record(fact)
    # A later prerequisite may invalidate an otherwise unchanged dependent reading.
    return replay == current and all(
        before[row.target.check].verdict == row.verdict for row in current.report(now).checks
    )


def _snapshot(report: Report) -> str:
    # A clock tick alone changes no decision. Expiry changes coverage.
    return digest(report.model_dump(mode="json", exclude={"at"}))


class Workflow(Message):
    """Persist this immutable host state alongside its authenticated journal."""

    audit: Audit
    budget: Count
    independent: bool = False
    approved: Fingerprint | None = None
    decisions: tuple[tuple[Stage, Count], ...] = ()
    discoveries: tuple[_Discovery, ...] = ()

    def _order(self, observations: int) -> int:
        for item in reversed(self.discoveries):
            if item.observations <= observations:
                return item.event.order + observations - item.observations
        return observations

    @property
    def position(self) -> int:
        return self._order(len(self.audit.facts))

    def _boundaries(self) -> dict[Stage, int]:
        # A supplied design or exploration predates any new input to this workflow.
        positions = dict(self.decisions)
        if self.audit.targets:
            positions.setdefault("design", self.position)
        if self.audit.exploration:
            positions.setdefault("explore", self.position)
        return positions

    def _add(self, event: Basis, question: str | None = None) -> Self:
        if (
            not event.eligible
            or event.revision != self.audit.revision
            or event.order <= self.position
            or any(d.event.ref == event.ref for d in self.discoveries)
            or any(event.ref in fact.refs for fact in self.audit.facts)
        ):
            raise rejected("INVALID_BASIS")
        scope = self.audit.scope(event.check) if event.check else self.audit.context
        item = _Discovery(event=event, scope=scope, observations=len(self.audit.facts), question=question)
        return self.model_copy(
            update={
                "discoveries": (*self.discoveries, item),
                "decisions": tuple(self._boundaries().items()),
                "approved": None,
            }
        )

    def context(self, event: Basis) -> Self:
        """Register a fact verified against the host journal. A model cannot supply this input."""
        if event.kind != "fact":
            raise rejected("CONTEXT_FACT_REQUIRED")
        return self._add(event)

    def discover(self, check: str | None, question: str, now: Stamp) -> Self:
        """Register a host-accepted risk, without inventing a reading or resolving it."""
        text = " ".join(question.split())
        known = (*self.audit.questions, *(d.question for d in self.discoveries if d.question))
        if (
            not text
            or text.startswith("Skipped:")
            or len(text) > 400
            or any(text.casefold() == " ".join(q.split()).casefold() for q in known)
        ):
            raise rejected("NEW_QUESTION_REQUIRED")
        if self.audit.next(now).stage not in {"explore", "audit"}:
            raise rejected("EXPLORATION_NOT_READY")
        event = Basis(
            kind="question",
            check=check,
            revision=self.audit.revision,
            order=self.position + 1,
            ref=digest([self.audit.context, check, text]),
            eligible=True,
        )
        plan = self.audit.model_copy(update={"questions": (*self.audit.questions, text), "facts": ()})
        return self._add(event, text).model_copy(update={"audit": self.audit.revised(plan)})

    def update(self, audit: Audit, now: Stamp) -> Self:
        """Accept only a trusted continuation, e.g. from collect, revised or skip_exploration."""
        old = self.audit
        added = audit.facts[len(old.facts) :]
        if (
            audit.run != old.run
            or audit.facts[: len(old.facts)] != old.facts
            or audit.challenges[: len(old.challenges)] != old.challenges
            or not set(old.retired) <= set(audit.retired)
            or any(d.event.ref in f.refs for d in self.discoveries for f in added)
        ):
            raise rejected("INVALID_CONTINUATION")
        if audit == old:
            return self
        repeat = _repeat(old, audit, now)
        if (
            repeat
            and old.exploration
            and old.exploration.startswith("Skipped: ")
            and audit.review(now).stage == "explore"
        ):
            audit = audit.skip_exploration(old.exploration.removeprefix("Skipped: "), now)
        questions = list(audit.questions)
        rows = audit.report(now).checks
        for item in self.discoveries:
            question = item.question
            if not question or question not in old.questions:
                continue
            answered = any(
                row.evidence
                and row.evidence in added
                and row.verdict != "INCONCLUSIVE"
                and item.event.check in (None, row.target.check)
                and audit.exploration == f"{question} [{row.evidence.refs[0]}]"
                for row in rows
            )
            if answered and question in questions:
                questions.remove(question)
            elif not answered and question not in questions:
                questions.append(question)
        audit = audit.model_copy(update={"questions": tuple(questions)})
        positions = self._boundaries()
        if audit.targets != old.targets or audit.context != old.context or audit.pins != old.pins:
            positions["design"] = self.position
        if audit.exploration and audit.exploration != old.exploration:
            positions["explore"] = self._order(len(audit.facts))
        updated = self.model_copy(update={"audit": audit, "decisions": tuple(positions.items()), "approved": None})
        if repeat and self.approved and self.report(now).stop is None:
            return updated.model_copy(update={"approved": _snapshot(updated.report(now))})
        return updated

    def _events(self, check: str | None, now: Stamp) -> Iterable[Basis]:
        audit = self.audit
        scope = audit.scope(check) if check else audit.context
        for item in self.discoveries:
            if item.scope == scope and (not item.question or item.question in audit.questions):
                yield item.event
        row = next((r for r in audit.report(now).checks if r.target.check == check), None)
        if row and row.evidence and row.verdict != "INCONCLUSIVE":
            fact = row.evidence
            index = audit.facts.index(fact)
            # A matching receipt adds history, but the first reading in the series is the basis.
            for i in range(index - 1, -1, -1):
                prior = audit.facts[i]
                if prior.scope == fact.scope and prior.refs[0] not in audit.retired:
                    if not _matches(prior, fact):
                        break
                    index, fact = i, prior
            for ref in fact.refs:
                yield Basis(
                    kind="fact",
                    check=check,
                    revision=audit.revision,
                    order=self._order(index) + 1,
                    ref=ref,
                    eligible=True,
                )

    def bases(self, check: str | None, now: Stamp, *, stage: Stage = "explore") -> tuple[str, ...]:
        return fresh_bases(
            self._events(check, now), check=check, revision=self.audit.revision, after=self._boundaries().get(stage)
        )

    def next(self, now: Stamp) -> Step:
        if not self.budget:
            return Step(stage="report", reason="BUDGET_EXHAUSTED")
        step = self.audit.next(now)
        if step.stage == "audit":
            screen = self.report(now)
            if screen.next.stage != "report" or screen.stop != "REVIEW_INCOMPLETE":
                return screen.next
        return step

    def propose(self, proposal: Proposal, now: Stamp) -> tuple[Self, Step]:
        """Narrow a ready step or revisit a check once. No operation is dispatched."""
        step = self.next(now)
        if not self.budget:
            return self, step
        stage, check, ref = proposal.stage, proposal.check, proposal.ref
        if stage in {"audit", "report"}:
            raise rejected("HOST_DECISION_REQUIRED")
        positions = self._boundaries()
        if ref is not None and not fresh_basis(
            ref, self._events(check, now), check=check, revision=self.audit.revision, after=positions.get(stage)
        ):
            raise rejected("FRESH_BASIS_REQUIRED")
        if stage == "explore" and stage in positions and ref is None:
            raise rejected("FRESH_BASIS_REQUIRED")
        revisit = ref and stage in {"explore", "design"} and step.stage in {"criteria", "audit", "report", "explore"}
        if not revisit and (stage != step.stage or (check not in step.targets if check else bool(step.targets))):
            raise rejected("STEP_NOT_AVAILABLE")
        audit = self.audit
        if revisit and audit.exploration:
            audit = audit.model_copy(update={"exploration": None})
        positions[stage] = self.position
        reason = f"Investigate {ref}" if ref else step.reason
        updated = self.model_copy(
            update={"audit": audit, "decisions": tuple(positions.items()), "budget": self.budget - 1, "approved": None}
        )
        return updated, Step(stage=stage, targets=(check,) if check else (), reason=reason)

    def report(self, now: Stamp) -> Report:
        steps = tuple(
            Step(
                stage="explore",
                reason=d.question or f"Context {d.event.ref}",
                targets=(d.event.check,) if d.event.check else (),
            )
            for d in self.discoveries
        )
        if not self.budget:
            return self.audit.report(now, stop="BUDGET_EXHAUSTED", steps=steps)
        if self.independent:
            pending = self.audit.report(now, stop="REVIEW_INCOMPLETE", steps=steps)
            # A challenged optional target can be absent from mandatory coverage.
            # It still needs a later observation before the reviewer can sign off.
            if pending.next.stage == "report" and pending.challenges:
                resolved = {
                    r.target.check: r.evidence.observed_at
                    for r in pending.checks
                    if r.evidence and r.verdict != "INCONCLUSIVE"
                }
                missing = tuple(dict.fromkeys(c.check for c in pending.challenges if resolved.get(c.check, "") <= c.at))
                if missing:
                    step = Step(stage="explore", reason="Recheck challenged evidence", targets=missing)
                    return pending.model_copy(update={"next": step})
            if self.approved != _snapshot(pending):
                return pending
        stop = (
            "EXPLORATION_INCOMPLETE"
            if self.audit.plan_ref and "explore" in dict(self.decisions) and self.audit.review(now).stage == "explore"
            else None
        )
        return self.audit.report(now, stop=stop, steps=steps)

    async def review(self, auditor: Auditor, *, clock: Callable[[], Stamp] = utc_now, timeout: float = 30) -> Self:
        """Ask the selected reviewer only on a complete, unreviewed host snapshot."""
        pending = self.model_copy(update={"independent": True})
        now = clock()
        screen = pending.report(now)
        if screen.stop != "REVIEW_INCOMPLETE" or screen.next.stage != "report" or timeout <= 0:
            return pending
        try:
            async with asyncio.timeout(timeout) as limit:
                answer = await auditor(screen)
        except Exception:
            return pending
        now = clock()
        if (
            limit.expired()
            or now < screen.at
            or not isinstance(answer, Review)
            or answer.snapshot != digest(screen)
            or _snapshot(pending.report(now)) != _snapshot(screen)
        ):
            return pending
        if answer.decision == "approve":
            return pending.model_copy(update={"approved": _snapshot(screen)})
        objection = answer.decision
        try:
            challenged = self.audit.challenge(objection.check, objection.ref, objection.reason, now)
        except RuntimeFailure:
            return pending
        return pending.update(challenged, now)
