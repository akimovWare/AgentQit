"""Pure coverage decisions over host-verified sources, obligations and observations."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, TypeAdapter, model_validator

from qa_autonomous.sdk.design import Fingerprint, Gap, Requirement, Source, SourcePins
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
    source_pins: SourcePins = Field(default=(), exclude_if=lambda pins: not pins)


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


class Challenge(Message):
    """An authenticated host's objection to a specific passing observation."""

    check: Id
    ref: Id
    reason: Text
    at: Stamp
    affected: tuple[Id, ...]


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
    challenges: tuple[Challenge, ...] = Field(default=(), exclude_if=lambda items: not items)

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
        lines.extend(f"Unavailable {s.ref}@{s.revision} / {s.unavailable}" for s in self.sources if s.unavailable)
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
            if row.reason == "UNMET_DEPENDENCY" and t.prerequisites:
                if e and e.verdict == "FAIL":
                    detail += f"  Historical FAIL at {e.observed_at} ({e.reason})."
                detail += f"  Requires a current pass for {', '.join(t.prerequisites)}"
                detail += " at or before this observation." if e else " before observation."
            if row.redundant:
                detail += f"  Additional matches: {len(row.redundant)}"
            lines.append(detail)
        lines.extend(f"Challenge: {c.check} [{c.ref}] at {c.at} / {c.reason}" for c in self.challenges)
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
    challenges: tuple[Challenge, ...] = Field(default=(), exclude_if=lambda items: not items)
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
        for challenge in self.challenges:
            if (
                not challenge.reason.strip()
                or challenge.check not in challenge.affected
                or not any(
                    f.check == challenge.check
                    and challenge.ref in f.refs
                    and f.refs[0] in self.retired
                    and f.verdict == "PASS"
                    and f.observed_at <= challenge.at < f.valid_until
                    for f in self.facts
                )
            ):
                raise ValueError("Invalid challenge reference")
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
            or source.unavailable
            or source.kind not in ("requirement", "contract")
            or (source.ref, source.revision) not in self.pins
        ):
            return None
        if target.source_pins:
            pins = set(target.source_pins)
            inputs = [
                s for s in self.sources if (s.ref, s.revision) in pins and s.excerpt.strip() and not s.unavailable
            ]
            if (
                (source.ref, source.revision) not in pins
                or not pins.issubset(self.pins)
                or len(inputs) != len(pins)
                or not any(s.kind == "change" for s in inputs)
            ):
                return None
            context = digest(
                [self.run, self.task, self.plan_ref, self.revision, self.build, sorted(map(digest, inputs))]
            )
        else:
            if any(s.unavailable for s in self.sources):
                return None
            context = self.context
            if self.task:
                context = digest([context, sorted(map(digest, self.sources))])
        return digest([context, digest(source), criterion.behavior, digest(target)])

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
        if any(fact.check in c.affected and fact.observed_at <= c.at for c in self.challenges):
            return self
        exploration = self.exploration
        if exploration and exploration.startswith("Skipped:"):
            exploration = None
        return self.model_copy(update={"facts": (*self.facts, fact), "exploration": exploration})

    def challenge(self, check: str, ref: str, reason: str, now: Stamp) -> Self:
        """Withdraw a pass and dependent matches without changing any binding."""
        if not reason.strip() or len(reason) > 500:
            raise rejected("CHALLENGE_REASON_REQUIRED")
        row = next((r for r in self._coverage(now) if r.target.check == check), None)
        if not row or row.verdict != "PASS" or not row.evidence or ref not in row.evidence.refs:
            raise rejected("INVALID_CHALLENGE")
        affected = {check}
        while linked := {t.check for t in self.targets if affected.intersection(t.prerequisites)} - affected:
            affected.update(linked)
        event = Challenge(check=check, ref=ref, reason=reason, at=now, affected=tuple(sorted(affected)))
        # Retire earlier matches too. Removing only the latest could expose an older pass.
        retired = tuple(
            f.refs[0] for f in self.facts if (f.check in affected and f.verdict == "PASS") or f.refs[0] in self.retired
        )
        exploration = None if any(self._explored(key) for key in set(retired) - set(self.retired)) else self.exploration
        return self.model_copy(
            update={"retired": retired, "challenges": (*self.challenges, event), "exploration": exploration}
        )

    def _explored(self, ref: str) -> bool:
        """Match only the trailing journal reference appended by explore()."""
        return self.exploration is not None and self.exploration.endswith(f" [{ref}]")

    def _exploration_at(self, now: Stamp) -> str | None:
        """Credit an explicit skip or an active, scoped journal observation."""
        if not self.exploration:
            return None
        if self.exploration.startswith("Skipped: ") and self.exploration.removeprefix("Skipped: ").strip():
            return self.exploration
        for fact in reversed(self.facts):
            if (
                self._explored(fact.refs[0])
                and fact.refs[0] not in self.retired
                and fact.scope == self._scope(fact.check)
                and fact.observed_at <= now < fact.valid_until
                and fact.substantive
            ):
                return self.exploration
        return None

    def revised(self, plan: Self) -> Self:
        """Retain history across a redesign. Only unchanged bindings can use old evidence."""
        if plan.run != self.run or plan.facts:
            raise rejected("INVALID_REVISION")
        same = plan.context == self.context
        active = {plan._scope(t.check) for t in plan.targets}
        retired = tuple(f.refs[0] for f in self.facts if f.scope not in active or f.refs[0] in self.retired)
        gaps = list(plan.gaps)
        if self.task and self.task == plan.task and self.revision == plan.revision:
            # Dropping an outstanding source from the next snapshot is not a resolution.
            owed = {g.ref for g in self.gaps if g.reason in {"unavailable_source", "unverified_source"}}
            owed.update(s.ref for s in self.sources if (s.ref, s.revision) in self.pins)
            present = {s.ref for s in plan.sources if s.unavailable or (s.ref, s.revision) in plan.pins}
            for ref in sorted(owed - present):
                gap = Gap(reason="unverified_source", ref=ref)
                if gap not in gaps:
                    gaps.append(gap)
        if same:
            remaining = {t.check for t in plan.targets if t.mandatory}
            required = {t.check for t in self.targets if t.mandatory}
            required.update(g.ref for g in self.gaps if g.reason == "MISSING_MANDATORY_CHECK")
            gaps.extend(Gap(reason="MISSING_MANDATORY_CHECK", ref=k) for k in sorted(required - remaining))
        exploration = self.exploration if same and set(plan.sources) == set(self.sources) else None
        # A scoped exploration survives the return of an unrelated source.
        scoped = {t.check for t in plan.targets if t.source_pins}
        if any(f.check in scoped and self._explored(f.refs[0]) for f in self.facts):
            exploration = self.exploration
        if any(self._explored(ref) for ref in retired):
            exploration = None
        if (
            exploration
            and exploration.startswith("Skipped:")
            and (
                self.targets != plan.targets
                or self.criteria != plan.criteria
                or gaps
                or plan.questions
                or self.gaps
                or self.questions
                or set(self.pins) != set(plan.pins)
            )
        ):
            exploration = None
        return plan.model_copy(
            update={
                "facts": self.facts,
                "retired": retired,
                "challenges": self.challenges,
                "gaps": tuple(gaps),
                "exploration": exploration,
            }
        )

    def skip_exploration(self, reason: str, now: Stamp) -> Self:
        """A host can decline only an outstanding exploration after a complete, current review."""
        if not reason.strip() or len(reason) > 480:
            raise rejected("EXPLORATION_REASON_REQUIRED")
        if self.review(now).stage != "explore" or any(
            (row.target.mandatory and row.verdict != "PASS")
            or (row.evidence is not None and row.verdict == "INCONCLUSIVE" and row.reason != "STALE_EVIDENCE")
            for row in self._coverage(now)
        ):
            raise rejected("EXPLORATION_NOT_READY")
        return self.model_copy(update={"exploration": f"Skipped: {reason}"})

    def _check_probe(self, check: str | None, rows: tuple[Coverage, ...]) -> str | None:
        pending = self._unresolved_probe(rows)
        if pending is not None and pending != check:
            raise rejected("UNRESOLVED_EXPLORATION")
        return pending

    def reopen_exploration(self, check: str | None, now: Stamp) -> Self:
        """A new proposal cannot withdraw the evidence for an unresolved probe."""
        if not self.exploration or self._check_probe(check, self._coverage(now)):
            return self
        return self.model_copy(update={"exploration": None})

    def explore(self, question: str, fact: Evidence, now: Stamp) -> Self:
        if not question.strip() or len(question) > 400:
            raise rejected("QUESTION_REQUIRED")
        updated = self.record(fact)
        if updated is self or not fact.observed_at <= now < fact.valid_until or not fact.substantive:
            return self
        rows = self._coverage(now)
        self._check_probe(fact.check, rows)
        if not any(row.verdict == "PASS" for row in rows):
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

    def _grounding(self) -> Step | None:
        deferred = {g.ref for g in self.gaps if g.reason == "unavailable_source"}
        sources = {s.ref: s for s in self.sources if s.excerpt.strip() or (s.unavailable and s.ref in deferred)}
        missing = tuple(k for k, v in self.pins if k not in sources or sources[k].revision != v)
        missing += tuple(
            s.ref for s in self.sources if s.unavailable and s.ref not in deferred and s.ref not in missing
        )
        missing += tuple(g.ref for g in self.gaps if g.reason == "unverified_source" and g.ref not in missing)
        if missing or not self.pins or any(g.reason == "incomplete_sources" for g in self.gaps):
            return Step(stage="sources", reason="Verify missing or changed source revisions", targets=missing)
        anchored = {
            k for k, _ in self.pins if not sources[k].unavailable and sources[k].kind in ("requirement", "contract")
        }
        uncovered = tuple(
            k
            for k, _ in self.pins
            if not sources[k].unavailable
            and sources[k].kind == "requirement"
            and not any(c.source == k for c in self.criteria)
        )
        if (
            uncovered
            or not self.criteria
            or any(c.source not in anchored or not c.behavior.strip() for c in self.criteria)
        ):
            return Step(
                stage="criteria", reason="Confirm expectations against requirements or contracts", targets=uncovered
            )
        if any(g.reason.startswith("unexamined_") for g in self.gaps):
            return Step(stage="criteria", reason="Confirm unexamined sources")
        return None

    def _disputed(self) -> tuple[str, ...]:
        refs = {g.ref for g in self.gaps if g.reason in {"open_question", "OPEN_CRITERION"}}
        return tuple(c.name for c in self.criteria if c.name in refs or c.source in refs)

    def _missing_design(self) -> tuple[str, ...]:
        required = self.required_checks
        bound = {t.criterion for t in self.targets if t.check in required or self.plan_ref is not None}
        return tuple(c.name for c in self.criteria if c.name not in bound)

    def _planning(self) -> Step | None:
        if disputed := self._disputed():
            return Step(stage="criteria", reason="Resolve disputed expectations", targets=disputed)
        missing = self._missing_design()
        if missing or any(t.criterion not in {c.name for c in self.criteria} for t in self.targets):
            return Step(stage="design", reason="Bind mandatory checks to confirmed criteria", targets=missing)
        if self.questions or any(g.reason == "open_question" for g in self.gaps):
            return Step(stage="criteria", reason="Resolve open questions")
        return None

    def _coverage(self, now: Stamp) -> tuple[Coverage, ...]:
        _STAMP.validate_python(now, strict=True)
        rows = []
        retired = set(self.retired)
        open_criteria = self._disputed()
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
            if t.criterion in open_criteria:
                verdict, reason = "INCONCLUSIVE", "OPEN_CRITERION"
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
        if step := self._grounding():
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
        if not self.facts and (step := self._planning()):
            return step
        if not self._exploration_at(now) and any(r.verdict == "PASS" for r in rows):
            return Step(
                stage="explore",
                reason="Investigate an adjacent risk or explain the omission",
                targets=tuple(r.target.check for r in rows if r.verdict == "PASS"),
            )
        return Step(stage="audit", reason="Check coverage against host evidence")

    def _unresolved_probe(self, rows: tuple[Coverage, ...]) -> str | None:
        # Coverage can select an earlier dispute than the last reading used for exploration.
        probe = next((f for f in reversed(self.facts) if self._explored(f.refs[0])), None)
        if probe:
            for row in rows:
                if (
                    row.verdict == "INCONCLUSIVE"
                    and row.reason != "STALE_EVIDENCE"
                    and row.evidence
                    and row.evidence.scope == probe.scope
                ):
                    return row.target.check
        return None

    def review(self, now: Stamp) -> Step:
        """Return the host's decision after auditing, even if execution stopped early."""
        if step := self._grounding() or self._planning():
            return step
        rows = self._coverage(now)
        pending = self._unresolved_probe(rows)
        gaps = [
            r.target.check
            for r in rows
            if r.verdict == "INCONCLUSIVE" and (r.target.mandatory or r.target.check == pending)
        ]
        gaps.extend(g.ref for g in self.gaps)
        if gaps:
            return Step(stage="design", reason="Resolve evidence gaps", targets=tuple(dict.fromkeys(gaps)))
        if not self._exploration_at(now) and any(r.verdict == "PASS" for r in rows):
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
        if decision.stage == "criteria":
            if not self.criteria and not self.targets and not self.facts and not (stop or "").strip():
                stop = "NEEDS_DECISION"
            known = {g.ref for g in gaps} | set(self._disputed())
            gaps.extend(Gap(ref=k, reason="UNCOVERED") for k in self._missing_design() if k not in known)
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
            exploration=self._exploration_at(now),
            next=decision,
            stop=stop,
            history=self.facts,
            steps=steps,
            challenges=self.challenges,
        )
