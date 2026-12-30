"""Strict event, snapshot and decision types for the public stages API."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, Self, get_args

from pydantic import Field, model_validator

from qa_autonomous.sdk.basis import Basis, RefKind
from qa_autonomous.sdk.messages import Count, Id, Message, Positive, Text, UniqueJSON, rejected

type Stage = Literal["sources", "criteria", "design", "execute", "explore", "audit", "report"]
type Status = Literal["active", "completed", "skipped", "reopened", "resumed", "needs_decision", "facts_only"]
SkipReason = Literal["empty_scope", "already_checked", "no_test_target", "no_extra_risk", "ledger_only"]
GapReason = Literal["unavailable", "needs_answer", "not_checked"]
ReturnReason = Literal["new_fact", "new_question"]

_SKIP_REASON: dict[Stage, SkipReason] = {
    "sources": "empty_scope",
    "criteria": "already_checked",
    "design": "no_test_target",
    "execute": "no_test_target",
    "explore": "no_extra_risk",
    "audit": "already_checked",
    "report": "ledger_only",
}


def skip_reason(stage: Stage) -> SkipReason:
    """Return the explanation for a proposed omission. The state decides availability."""
    return _SKIP_REASON[stage]


def _matches_return(reason: str | None, kind: RefKind | None) -> bool:
    return (reason, kind) in (("new_fact", "fact"), ("new_question", "question"))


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
    ref_kind: RefKind | None = Field(default=None, exclude_if=lambda kind: kind is None)

    @classmethod
    def from_reason(
        cls,
        stage: Stage,
        reason: Literal["artifacts"] | GapReason | ReturnReason | SkipReason,
        ref: str | None = None,
        *,
        check: str | None = None,
        ref_kind: RefKind | None = None,
    ) -> Self:
        """Translate a compact reason into a proposal without authorizing the action."""
        if reason == "artifacts":
            action = "complete"
        elif reason in get_args(GapReason):
            action = "needs_decision"
        elif reason in get_args(ReturnReason):
            action = "revisit"
            if ref is None or not _matches_return(reason, ref_kind):
                ref = ref_kind = None
        elif reason in get_args(SkipReason):
            action = "skip"
            if reason != _SKIP_REASON.get(stage):
                reason = None
        else:
            raise ValueError("Unknown stage proposal reason")
        return cls(stage=stage, action=action, check=check, ref=ref, reason=reason, ref_kind=ref_kind)

    @model_validator(mode="after")
    def typed_return(self) -> Self:
        if self.ref_kind is not None and (
            self.action != "revisit" or self.ref is None or not _matches_return(self.reason, self.ref_kind)
        ):
            raise ValueError("A typed return requires a matching reason and reference")
        return self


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
    ref_kind: RefKind | None = Field(default=None, exclude_if=lambda kind: kind is None)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.status == "facts_only" and self.stage not in {"audit", "report"}:
            raise ValueError("Only audit and report summaries can be omitted")
        if self.ref_kind is not None and (self.status != "reopened" or not _matches_return(self.reason, self.ref_kind)):
            raise ValueError("A typed return requires a matching reason")
        if not self.reason.strip() or (self.status == "reopened" and self.ref is None):
            raise ValueError("Explain each decision and cite a basis for a return")
        if self.stage == "execute" and self.status == "reopened" and self.check is None:
            raise ValueError("A repeat execution requires a named check")
        if self.ref and self.status not in {"reopened", "completed"}:
            raise ValueError("Only a return or completion can cite a reference")
        return self

    def payload(self) -> dict[str, object]:
        """Keep the original decision. Its position belongs to the host journal."""
        return self.model_dump(mode="json", exclude={"order"})

    @classmethod
    def from_payload(cls, payload: Mapping[str, object], *, order: int) -> Self:
        """Restore a decision at the verified position supplied by the host."""
        if not isinstance(payload, Mapping) or "order" in payload:
            raise ValueError("Supply the event payload without a journal position")
        return cls.model_validate({**payload, "order": order})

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
            or (self.ref_kind is not None and source.kind != self.ref_kind)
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
    """Ordered choices and host events for a single planning response."""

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


class Turn(Decisions):
    """Append events once, then follow the selected work under host authority."""

    next: Step
    review_required: bool
