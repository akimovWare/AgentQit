"""Pure coverage decisions over host-verified sources, obligations and observations."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import TypeAdapter, model_validator

from qa_autonomous.sdk.design import Fingerprint, Gap, Requirement, Source
from qa_autonomous.sdk.messages import (
    Id,
    Message,
    Operation,
    Refs,
    Stamp,
    Text,
    Verdict,
    digest,
    rejected,
    validate_prerequisites,
)

_STAMP = TypeAdapter(Stamp)

type Stage = Literal["sources", "criteria", "design", "execute", "explore", "audit", "report"]


class Step(Message):
    stage: Stage
    reason: Text
    targets: tuple[Id, ...] = ()


class Target(Message):
    check: Id
    criterion: Id
    subject: Id
    operation: Operation
    binding: Fingerprint
    expectation: Text | None = None
    mandatory: bool = True
    prerequisites: tuple[Id, ...] = ()


class Evidence(Message):
    """A trusted evaluator's projection of journal records. Never a model claim."""

    check: Id
    scope: Fingerprint
    refs: Refs
    observed_at: Stamp
    valid_until: Stamp
    verdict: Verdict
    reason: Text
    expected: Text | None = None
    actual: Text | None = None

    @property
    def substantive(self) -> bool:
        return bool((self.expected or "").strip() and (self.actual or "").strip())

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.observed_at >= self.valid_until or not self.reason.strip():
            raise ValueError("Invalid observation window or reason")
        return self


class Coverage(Message):
    target: Target
    verdict: Verdict
    reason: Text
    evidence: Evidence | None
    redundant: tuple[Id, ...] = ()


class Report(Message):
    run: Id
    task: Id | None = None
    plan_ref: Id | None = None
    revision: Id
    build: Id
    at: Stamp
    verdict: Verdict
    pins: tuple[tuple[Id, Id], ...]
    sources: tuple[Source, ...]
    criteria: tuple[Requirement, ...]
    checks: tuple[Coverage, ...]
    gaps: tuple[Gap, ...]
    questions: tuple[Text, ...]
    exploration: Text | None
    next: Step
    stop: Text | None
    history: tuple[Evidence, ...]
    steps: tuple[Step, ...]

    def text(self) -> str:
        closed = sum(c.verdict != "INCONCLUSIVE" for c in self.checks if c.target.mandatory)
        total = sum(c.target.mandatory for c in self.checks)
        lines = [f"{self.run} @ {self.revision} / {self.build}  {self.verdict}  {closed}/{total} mandatory checked"]
        if self.steps:
            lines.append("Path: " + " -> ".join(step.stage for step in self.steps))
            for previous, step in zip(self.steps, self.steps[1:], strict=False):
                if previous.stage == "audit" and step.stage != "report":
                    lines.append(f"Revisit {step.stage}: {step.reason} {' '.join(step.targets)}")
        versions = {s.ref: s.revision for s in self.sources}
        for c in self.criteria:
            lines.append(f"{c.name} [{c.source}@{versions.get(c.source, '?')}] {c.behavior}")
            lines.append(f"  Risk: {c.risk}")
        for row in self.checks:
            t, e = row.target, row.evidence
            detail = f"{t.criterion} / {t.check} ({t.subject}) {row.verdict} {row.reason}"
            expected = t.expectation or (e.expected if e else None)
            if expected:
                detail += f"  expected={expected}"
            if e:
                if t.expectation and t.expectation != e.expected:
                    detail += f" oracle={e.expected}"
                detail += f" observed={e.actual} [{', '.join(e.refs)}]"
            if row.redundant:
                detail += f"  Additional matches: {len(row.redundant)}"
            lines.append(detail)
        lines.extend(f"Gap: {g.ref} / {g.reason}" for g in self.gaps)
        lines.extend(f"Question: {q}" for q in self.questions)
        if self.exploration:
            lines.append(f"Exploration: {self.exploration}")
        if self.stop:
            lines.append(f"Stopped: {self.stop}")
        lines.append(f"Next: {self.next.stage} / {self.next.reason} {' '.join(self.next.targets)}".rstrip())
        return "\n".join(" ".join(line.splitlines()) for line in lines)


class Audit(Message):
    """Immutable input to a host's next decision. No clock, model, tools or write authority."""

    run: Id
    task: Id | None = None
    plan_ref: Id | None = None
    revision: Id
    build: Id
    pins: tuple[tuple[Id, Id], ...]
    sources: tuple[Source, ...] = ()
    criteria: tuple[Requirement, ...] = ()
    targets: tuple[Target, ...] = ()
    gaps: tuple[Gap, ...] = ()
    questions: tuple[Text, ...] = ()
    facts: tuple[Evidence, ...] = ()
    retired: tuple[Id, ...] = ()
    exploration: Text | None = None

    @model_validator(mode="after")
    def unique(self) -> Self:
        for keys in (
            [key for key, _ in self.pins],
            [s.ref for s in self.sources],
            [c.name for c in self.criteria],
            [t.check for t in self.targets],
            [ref for f in self.facts for ref in f.refs],
        ):
            if len(set(keys)) != len(keys):
                raise ValueError("Ambiguous audit references")
        validate_prerequisites({t.check: t.prerequisites for t in self.targets})
        if self.exploration is not None and not self.exploration.strip():
            raise ValueError("Explain exploration or its omission")
        return self

    @property
    def context(self) -> str:
        changes = sorted(digest(s) for s in self.sources if s.kind in {"change", "context"})
        return digest([self.run, self.task, self.plan_ref, self.revision, self.build, changes])

    def scope(self, check: str) -> str:
        value = self._scope(check)
        if not value:
            raise rejected("UNBOUND_TARGET")
        return value

    def _scope(self, check: str) -> str | None:
        target = next((t for t in self.targets if t.check == check), None)
        criterion = target and next((c for c in self.criteria if c.name == target.criterion), None)
        source = criterion and next((s for s in self.sources if s.ref == criterion.source), None)
        if (
            not source
            or source.kind not in ("requirement", "contract")
            or (source.ref, source.revision) not in self.pins
        ):
            return None
        return digest([self.context, digest(source), criterion.behavior, digest(target)])

    def record(self, fact: Evidence) -> Self:
        if fact.scope != self.scope(fact.check):
            raise rejected("EVIDENCE_SCOPE_MISMATCH")
        for prior in self.facts:
            if prior == fact:
                return self
            if set(prior.refs).intersection(fact.refs):
                raise rejected("DUPLICATE_EVIDENCE")
            if prior.scope == fact.scope and fact.observed_at < prior.observed_at:
                return self
        return self.model_copy(update={"facts": (*self.facts, fact)})

    def revised(self, plan: Self) -> Self:
        """Retain history across a redesign. Only unchanged bindings can use old evidence."""
        if plan.run != self.run or plan.facts:
            raise rejected("INVALID_REVISION")
        same = plan.context == self.context
        active = {plan._scope(t.check) for t in plan.targets}
        retired = tuple(f.refs[0] for f in self.facts if f.scope not in active or f.refs[0] in self.retired)
        gaps = list(plan.gaps)
        if same:
            remaining = {t.check for t in plan.targets if t.mandatory}
            required = {t.check for t in self.targets if t.mandatory}
            required.update(g.ref for g in self.gaps if g.reason == "MISSING_MANDATORY_CHECK")
            gaps.extend(Gap(reason="MISSING_MANDATORY_CHECK", ref=k) for k in sorted(required - remaining))
        return plan.model_copy(
            update={
                "facts": self.facts,
                "retired": retired,
                "gaps": tuple(gaps),
                "exploration": self.exploration if same and set(plan.sources) == set(self.sources) else None,
            }
        )

    def skip_exploration(self, reason: str) -> Self:
        if not reason.strip() or len(reason) > 480:
            raise rejected("EXPLORATION_REASON_REQUIRED")
        return self.model_copy(update={"exploration": f"Skipped: {reason}"})

    def explore(self, question: str, fact: Evidence, now: Stamp) -> Self:
        if not question.strip() or len(question) > 400:
            raise rejected("QUESTION_REQUIRED")
        updated = self.record(fact)
        if updated is self or not fact.observed_at <= now < fact.valid_until or not fact.substantive:
            return self
        if not any(row.verdict == "PASS" for row in self._coverage(now)):
            raise rejected("EXPLORATION_REQUIRES_OBSERVATION")
        return updated.model_copy(update={"exploration": f"{question} [{fact.refs[0]}]"})

    @property
    def required_checks(self) -> set[str]:
        """Checks needed to decide mandatory outcomes, including their prerequisites."""
        required = {t.check for t in self.targets if t.mandatory}
        links = {t.check: t.prerequisites for t in self.targets}
        pending = list(required)
        while pending:
            for key in links[pending.pop()]:
                if key not in required:
                    required.add(key)
                    pending.append(key)
        return required

    def _planning(self) -> Step | None:
        sources = {s.ref: s for s in self.sources if s.excerpt.strip()}
        missing = tuple(k for k, v in self.pins if k not in sources or sources[k].revision != v)
        if missing or not self.pins or any(g.reason in {"incomplete_sources", "unverified_source"} for g in self.gaps):
            return Step(stage="sources", reason="Verify missing or changed source revisions", targets=missing)
        anchored = {k for k, _ in self.pins if sources[k].kind in ("requirement", "contract")}
        uncovered = tuple(
            k
            for k, _ in self.pins
            if sources[k].kind == "requirement" and not any(c.source == k for c in self.criteria)
        )
        if (
            uncovered
            or not self.criteria
            or any(c.source not in anchored or not c.behavior.strip() for c in self.criteria)
        ):
            return Step(
                stage="criteria", reason="Confirm expectations against requirements or contracts", targets=uncovered
            )
        if self.questions or any(g.reason.startswith("unexamined_") for g in self.gaps):
            return Step(stage="criteria", reason="Resolve open questions")
        required = self.required_checks
        bound = {t.criterion for t in self.targets if t.check in required or self.plan_ref is not None}
        missing = tuple(c.name for c in self.criteria if c.name not in bound)
        if missing or any(t.criterion not in {c.name for c in self.criteria} for t in self.targets):
            return Step(stage="design", reason="Bind mandatory checks to confirmed criteria", targets=missing)
        return None

    def _coverage(self, now: Stamp) -> tuple[Coverage, ...]:
        _STAMP.validate_python(now, strict=True)
        rows = []
        retired = set(self.retired)
        for t in self.targets:
            scope = self._scope(t.check)
            facts = [f for f in self.facts if f.check == t.check and f.scope == scope and f.refs[0] not in retired]
            # Confirmed failures survive additional matches. A disputed pass needs a revised check.
            live = [f for f in facts if f.observed_at <= now < f.valid_until and f.substantive]
            failure = next((f for f in live if f.verdict == "FAIL"), None)
            disputed = next((f for f in live if f.verdict == "INCONCLUSIVE"), None)
            fact = failure or disputed or (facts[-1] if facts else None)
            reason = "NOT_OBSERVED"
            verdict = "INCONCLUSIVE"
            if fact:
                reason = fact.reason
                if not fact.observed_at <= now < fact.valid_until:
                    reason = "STALE_EVIDENCE"
                elif not fact.substantive:
                    reason = "INCOMPLETE_EVIDENCE"
                else:
                    verdict = fact.verdict
            redundant = tuple(f.refs[0] for f in live if f.verdict == "PASS" and f is not fact)
            rows.append(Coverage(target=t, verdict=verdict, reason=reason, evidence=fact, redundant=redundant))
        # Only a current pass established before the dependent observation can unlock it.
        passed: dict[str, Stamp] = {}
        blocked = {g.ref for g in self.gaps}

        def ready(row: Coverage) -> bool:
            at = row.evidence.observed_at if row.evidence else now
            return all(key in passed and passed[key] <= at for key in row.target.prerequisites)

        pending = [r for r in rows if r.verdict == "PASS" and r.target.check not in blocked]
        while unlocked := [r for r in pending if r.target.check not in passed and ready(r)]:
            passed.update((r.target.check, r.evidence.observed_at) for r in unlocked)
        return tuple(
            r if ready(r) else r.model_copy(update={"verdict": "INCONCLUSIVE", "reason": "UNMET_DEPENDENCY"})
            for r in rows
        )

    def next(self, now: Stamp) -> Step:
        step = self._planning()
        if step and (step.stage != "design" or not self.gaps):
            return step
        rows = self._coverage(now)
        blocked = {g.ref for g in self.gaps}
        required = self.required_checks
        pending = tuple(
            r.target.check
            for r in rows
            if r.target.check in required
            and r.reason == "NOT_OBSERVED"
            and r.evidence is None
            and r.target.check not in blocked
            and self._scope(r.target.check)
        )
        if pending:
            return Step(stage="execute", reason="Collect independent observations", targets=pending)
        if step:
            return step
        if not self.exploration and any(r.verdict == "PASS" for r in rows):
            return Step(
                stage="explore",
                reason="Investigate an adjacent risk or explain the omission",
                targets=tuple(r.target.check for r in rows if r.verdict == "PASS"),
            )
        return Step(stage="audit", reason="Check coverage against host evidence")

    def review(self, now: Stamp) -> Step:
        """Return the host's decision after auditing, even if execution stopped early."""
        if step := self._planning():
            return step
        rows = self._coverage(now)
        gaps = [r.target.check for r in rows if r.target.mandatory and r.verdict == "INCONCLUSIVE"]
        gaps.extend(g.ref for g in self.gaps)
        if gaps:
            return Step(stage="design", reason="Resolve evidence gaps", targets=tuple(dict.fromkeys(gaps)))
        if not self.exploration and any(r.verdict == "PASS" for r in rows):
            return self.next(now)
        return Step(stage="report", reason="All mandatory checks have conclusive evidence")

    def report(self, now: Stamp, *, stop: str | None = None, steps: tuple[Step, ...] = ()) -> Report:
        decision = self.review(now)
        rows = self._coverage(now)
        failed = any(r.target.mandatory and r.verdict == "FAIL" for r in rows)
        # A journal view reports the product result independently of a suggested exploration.
        complete = any(r.target.mandatory for r in rows) and (
            decision.stage == "report" or (self.plan_ref is not None and decision.stage == "explore")
        )
        verdict = "FAIL" if failed else "PASS" if complete and not stop else "INCONCLUSIVE"
        gaps = list(self.gaps)
        if decision.stage in {"sources", "criteria", "design"}:
            reasons = {"sources": "UNVERIFIED_SOURCE", "criteria": "OPEN_CRITERION", "design": "UNCOVERED"}
            known = {g.ref for g in gaps}
            for ref in decision.targets or (self.run,):
                if ref not in known:
                    reason = next(
                        (
                            r.reason
                            for r in rows
                            if r.target.check == ref
                            and r.reason
                            in {"NOT_OBSERVED", "STALE_EVIDENCE", "INCOMPLETE_EVIDENCE", "UNMET_DEPENDENCY"}
                        ),
                        reasons[decision.stage],
                    )
                    gaps.append(Gap(ref=ref, reason=reason))
        return Report(
            run=self.run,
            task=self.task,
            plan_ref=self.plan_ref,
            pins=self.pins,
            revision=self.revision,
            build=self.build,
            at=now,
            verdict=verdict,
            sources=self.sources,
            criteria=self.criteria,
            checks=rows,
            gaps=tuple(gaps),
            questions=self.questions,
            exploration=self.exploration,
            next=decision,
            stop=stop,
            history=self.facts,
            steps=steps,
        )
