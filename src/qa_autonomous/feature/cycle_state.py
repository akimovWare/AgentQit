"""Pinned inputs, read receipts and checkpoints for the prepared feature host."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from qa_autonomous.feature.advice import Session
from qa_autonomous.feature.design import vectors
from qa_autonomous.feature.runner import Observation, Signal
from qa_autonomous.feature.workflow import Workflow
from qa_autonomous.sdk.design import Binding, Feature, Fingerprint
from qa_autonomous.sdk.messages import Count, Id, Message, Positive, Stamp, UniqueJSON, digest, rejected
from qa_autonomous.sdk.stages import Step


class Request(UniqueJSON, Message):
    schema_id: Literal["qa.cycle/v1"] = Field(alias="schema")
    project: Id
    goal: Id
    request_id: Id
    planning_ref: Fingerprint | None = Field(default=None, exclude_if=lambda ref: ref is None)
    max_reads: Annotated[int, Field(ge=1, le=200)] = 20
    max_reviews: Annotated[int, Field(ge=1, le=20)] = 3
    seconds: Annotated[int, Field(ge=1, le=86400)] = 900


class Variant(Message):
    vector: Fingerprint
    value: Signal


class Check(Message):
    binding: Binding
    expected: Signal | tuple[Variant, ...]

    def oracle(self, key: str) -> Signal:
        if isinstance(self.expected, tuple):
            return next(v.value for v in self.expected if v.vector == key)
        return self.expected


class Profile(Message):
    """Host input only. Every approved vector has a host-owned expectation."""

    project: Id
    build: Id
    subject: Id
    catalog: Fingerprint
    feature: Feature
    permissions: Literal["observe"] = "observe"
    checks: Annotated[tuple[Check, ...], Field(min_length=1, max_length=20)]

    @model_validator(mode="after")
    def complete(self) -> Self:
        capabilities = [c.binding.capability for c in self.checks]
        objectives = self.feature.objectives
        if len(set(capabilities)) != len(capabilities) or sorted(capabilities) != sorted(
            o.capability for o in objectives
        ):
            raise ValueError("Bind each approved objective to one prepared observation")
        for obj in objectives:
            expected = self.check(obj.capability).expected
            if not obj.factors and not isinstance(expected, tuple):
                continue
            if not isinstance(expected, tuple) or sorted(v.vector for v in expected) != sorted(
                v.key for v in vectors(obj)
            ):
                raise ValueError("Pin one expectation per approved vector")
        return self

    def check(self, capability: str) -> Check:
        return next(c for c in self.checks if c.binding.capability == capability)


class Ticket(Message):
    run_id: Id
    action: Id
    attempt: Id
    check: Id
    scope: Fingerprint
    subject: Id
    vector: Fingerprint
    build: Id
    binding: Binding
    issued_at: Stamp
    until: Stamp


class Sample(Message):
    ticket: Ticket
    observed_at: Stamp
    valid_until: Stamp
    value: Signal

    source_attempt: Id | None = Field(default=None, exclude_if=lambda v: v is None)
    source_session: Id | None = Field(default=None, exclude_if=lambda v: v is None)

    def reading(self) -> Observation:
        t = self.ticket
        return Observation(
            attempt=t.attempt,
            subject=t.subject,
            vector=t.vector,
            build=t.build,
            operation=t.binding.operation,
            definition=t.binding.definition_sha256,
            value=self.value,
            evidence=digest(self),
        )


class Action(Message):
    action: Id
    position: Positive
    step: Step
    check: Id | None
    until: Stamp
    reads: Count
    outcome: Id = "PENDING"
    snapshot: Fingerprint | None = None


class Cycle(UniqueJSON, Message):
    run_id: Id
    request: Request
    profile: Profile
    stamp: Fingerprint
    created_at: Stamp
    deadline: Stamp
    at: Stamp
    version: Count = 0
    status: Literal["READY", "RUNNING", "WAITING", "BLOCKED", "COMPLETED", "CANCELLED"] = "READY"
    reason: Id = "ACCEPTED"
    flow: Workflow
    actions: tuple[Action, ...] = ()
    samples: tuple[Sample, ...] = ()
    session: Session | None = Field(default=None, exclude_if=lambda s: s is None)

    @property
    def terminal(self) -> bool:
        return self.status in {"BLOCKED", "COMPLETED", "CANCELLED"}

    @property
    def pending(self) -> Action | None:
        return self.actions[-1] if self.actions and self.actions[-1].outcome == "PENDING" else None

    @property
    def reads(self) -> int:
        return sum(a.reads for a in self.actions)

    @property
    def reviews(self) -> int:
        return sum(a.step.stage == "audit" for a in self.actions)

    def verify(self) -> None:
        """Resolve every fact, including retired evidence, against its original scoped receipts."""
        if self.session:
            session = self.session
            if (
                self.stamp != digest(session.model_copy(update={"calls": (), "approved": None}))
                or len(session.calls) > session.limits.max_calls
                or any(c.outcome == "PENDING" for c in session.calls[:-1])
                or (session.approved and (not session.calls or session.calls[0].outcome != "PLANNED"))
                or (not session.approved and (self.actions or self.flow.audit.targets))
                or (session.pending and self.pending)
            ):
                raise rejected("CORRUPT_STATE")
        if (
            self.flow.audit.run != self.run_id
            or self.flow.audit.build != self.profile.build
            or self.reads > self.request.max_reads
            or self.reviews > self.request.max_reviews
            or (self.status == "RUNNING") != bool(self.pending or (self.session and self.session.pending))
        ):
            raise rejected("CORRUPT_STATE")
        samples = {digest(s): s for s in self.samples}
        actions = {a.action: a for a in self.actions}
        bindings = {check.binding.capability: check for check in self.profile.checks}
        for sample in self.samples:
            ticket = sample.ticket
            action = actions.get(ticket.action)
            if (
                not action
                or ticket.check != action.check
                or ticket.until != action.until
                or ticket.run_id != self.run_id
                or ticket.subject != self.profile.subject
                or ticket.build != self.profile.build
                or ticket.scope != self.flow.audit.scope(ticket.check)
                or ticket.binding.capability not in bindings
                or bindings[ticket.binding.capability].binding != ticket.binding
                or not ticket.issued_at <= sample.observed_at < min(ticket.until, sample.valid_until)
            ):
                raise rejected("CORRUPT_EVIDENCE")
        for fact in self.flow.audit.facts:
            group = [samples.get(ref) for ref in fact.refs]
            if any(not s or s.ticket.check != fact.check or s.ticket.scope != fact.scope for s in group):
                raise rejected("CORRUPT_EVIDENCE")
            check = bindings[group[0].ticket.binding.capability]
            if (
                fact.expected != str(check.oracle(group[0].ticket.vector))
                or len({s.ticket.action for s in group}) != 1
                or fact.observed_at != max(s.observed_at for s in group)
                or fact.valid_until != min(s.valid_until for s in group)
                or fact.actual != ", ".join(str(s.value) for s in group)
            ):
                raise rejected("CORRUPT_EVIDENCE")

    def summary(self) -> dict:
        return {
            "run_id": self.run_id,
            "request_id": self.request.request_id,
            "project": self.profile.project,
            "goal": self.request.goal,
            "version": self.version,
            "status": self.status,
            "reason": self.reason,
            "usage": {
                "reads": self.reads,
                "reviews": self.reviews,
                "model_calls": len(self.session.calls) if self.session else 0,
                "tokens": self.session.tokens if self.session else 0,
            },
        }

    def snapshot(self) -> dict:
        if not self.terminal:
            raise rejected("REPORT_PENDING")
        self.verify()
        report = (
            self.flow.report(self.at)
            if self.status == "COMPLETED"
            else self.flow.audit.report(self.at, stop=self.reason)
        )
        return {
            **self.summary(),
            **({"planning": self.session.model_dump(mode="json")} if self.session else {}),
            "schema": "qa.cycle-report/v1",
            "verdict": report.verdict,
            "created_at": self.created_at,
            "finished_at": self.at,
            "request": self.request.model_dump(mode="json"),
            "profile": self.profile.model_dump(mode="json"),
            "audit": report.model_dump(mode="json"),
            "actions": [a.model_dump(mode="json") for a in self.actions],
            "journal": [
                {
                    "ref": digest(s),
                    "action": s.ticket.action,
                    "attempt": s.ticket.attempt,
                    "operation": s.ticket.binding.operation,
                    "observed_at": s.observed_at,
                    **(
                        {"source_attempt": s.source_attempt, "source_session": s.source_session}
                        if s.source_attempt
                        else {}
                    ),
                }
                for s in self.samples
            ],
        }
