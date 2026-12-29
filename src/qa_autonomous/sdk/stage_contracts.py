"""Strict event, snapshot and decision types for the public stages API."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, Self

from pydantic import PrivateAttr, model_validator

from qa_autonomous.sdk.basis import Basis
from qa_autonomous.sdk.messages import Count, Id, Message, Positive, Text, UniqueJSON, rejected

type Stage = Literal["sources", "criteria", "design", "execute", "explore", "audit", "report"]
type Status = Literal["active", "completed", "skipped", "reopened", "resumed", "needs_decision", "facts_only"]


class Step(Message):
    stage: Stage
    reason: Text
    targets: tuple[Id, ...] = ()


class Proposal(UniqueJSON, Message):
    stage: Stage
    check: Id | None
    ref: Id | None = None
    action: Literal["select", "complete", "skip", "revisit", "needs_decision"] = "select"
    reason: Text | None = None


class Observation(UniqueJSON, Basis):
    turn: Count
    stage: Stage | None = None
    verifies: tuple[Id, ...] = ()
    role: Literal["context", "finding", "verification"] = "context"

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.kind == "question" and self.role != "context":
            raise ValueError("A question cannot attest to an observation")
        if self.role == "verification" and not (self.check or self.verifies):
            raise ValueError("Verification needs a target")
        if self.verifies and (self.role != "verification" or len(set(self.verifies)) != len(self.verifies)):
            raise ValueError("Only verification can attest to distinct targets")
        return self


class StageEvent(UniqueJSON, Message):
    stage: Stage
    status: Status
    revision: Id
    order: Positive
    turn: Count
    reason: Text
    check: Id | None = None
    ref: Id | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.status == "facts_only" and self.stage not in {"audit", "report"}:
            raise ValueError("Only audit and report summaries can be omitted")
        if not self.reason.strip() or (self.status == "reopened" and self.ref is None):
            raise ValueError("Explain each decision and cite a basis for a return")
        if self.stage == "execute" and self.status == "reopened" and self.check is None:
            raise ValueError("A repeat execution requires a named check")
        if self.ref and self.status not in {"reopened", "completed"}:
            raise ValueError("Only a return or completion can cite a reference")
        return self

    def step(self) -> Step:
        return Step(stage=self.stage, reason=self.reason, targets=(self.check,) if self.check else ())

    def verify_reference(self, observations: Mapping[str, Observation], previous: StageEvent | None) -> None:
        """Replay the original scope and chronology. Eligibility can change after a decision."""
        if not self.ref:
            return
        source = observations.get(self.ref)
        if not source or source.revision != self.revision:
            raise rejected("UNKNOWN_EVIDENCE")
        if self.status == "reopened" and (
            not previous
            or source.order <= previous.order
            or source.check != self.check
            or (source.kind == "question" and source.turn >= self.turn)
        ):
            raise rejected("FRESH_BASIS_REQUIRED")


class Work(UniqueJSON, Message):
    """Current verified material and obligations. Missing inputs grant no credit."""

    turn: Count = 0
    active: Stage | None = None
    sources_ready: bool = False
    criteria_ready: bool = False
    has_plan: bool = True
    design_ready: bool = False
    unread_changes: tuple[Id, ...] = ()
    design_gaps: tuple[Id, ...] = ()
    required: tuple[Id, ...] = ()
    blocked: tuple[Id, ...] = ()
    audit_ready: bool = False
    no_target: bool = False
    pending_actions: tuple[Id, ...] = ()
    visible_refs: tuple[Id, ...] | None = None

    @model_validator(mode="after")
    def obligations(self) -> Self:
        if len(set(self.required)) != len(self.required) or not set(self.blocked) <= set(self.required):
            raise ValueError("Supply unique requirements and identify blocked checks within them")
        return self

    @property
    def inapplicable(self) -> bool:
        return (
            self.no_target
            and self.sources_ready
            and not (self.unread_changes or self.required or self.design_gaps or self.pending_actions)
        )


class Refusal(Message):
    proposal: Proposal
    reason: Text


class Decisions(Message):
    """Ephemeral result. Only the originating projection can advance it."""

    _origin: tuple[object, object, object] | None = PrivateAttr(default=None)
    outcomes: tuple[Proposal | Refusal, ...]
    priority: Step | None
    events: tuple[StageEvent, ...]
    facts_only: frozenset[Stage]

    @property
    def accepted(self) -> tuple[Proposal, ...]:
        return tuple(p for p in self.outcomes if isinstance(p, Proposal))

    @property
    def rejected(self) -> tuple[Refusal, ...]:
        return tuple(p for p in self.outcomes if isinstance(p, Refusal))


class Turn(Message):
    """Append events once, then follow the selected work under host authority."""

    events: tuple[StageEvent, ...]
    next: Step
    review_required: bool
