"""Host-approved planning inputs and receipt-bound decisions for one feature cycle."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from qa_autonomous.feature.design import TableDesigner
from qa_autonomous.sdk.completion import Completion, ProviderPin, Recording
from qa_autonomous.sdk.design import Analysis, Fingerprint, Proposal, Requirement, Scenario, Vector
from qa_autonomous.sdk.messages import Id, Message, Stamp, Text, UniqueJSON, Usage, canonical, rejected


class Limits(Message):
    max_calls: Annotated[int, Field(ge=1, le=32)] = 5
    max_tokens: Annotated[int, Field(ge=1, le=1000000)] = 30000
    timeout: Annotated[int, Field(ge=1, le=180)] = 60


class Criterion(Message):
    source: Id
    behavior: Text
    risk: Text


class Boundary(Message):
    objective: Id
    factor: Id
    threshold: int


class Advice(UniqueJSON, Message):
    mode: Literal["direct", "table", "select", "stop"]
    criteria: Annotated[tuple[Criterion, ...], Field(max_length=32)]
    boundaries: Annotated[tuple[Boundary, ...], Field(max_length=100)]
    choice: Id | None
    reason: Text


class Call(Message):
    call_id: Id
    prompt: Fingerprint
    until: Stamp
    outcome: Id = "PENDING"
    usage: Usage | None = None
    decision: Advice | None = None


class Session(Message):
    task: Text
    policy: Fingerprint
    pin: ProviderPin
    limits: Limits
    calls: tuple[Call, ...] = ()
    approved: Fingerprint | None = None

    @property
    def pending(self) -> Call | None:
        return self.calls[-1] if self.calls and self.calls[-1].outcome == "PENDING" else None

    @property
    def tokens(self) -> int | None:
        if any(not c.usage or c.usage.total is None for c in self.calls):
            return None
        return sum(c.usage.total for c in self.calls)

    def close_pending(self, reason: Id) -> Session:
        if not self.pending:
            return self
        closed = self.pending.model_copy(update={"outcome": reason})
        return self.model_copy(update={"calls": (*self.calls[:-1], closed)})

    def recording(self) -> Recording:
        entries = []
        for call in self.calls:
            if not call.decision or not call.usage:
                raise rejected("INCOMPLETE_RECORDING")
            entries.append(Completion(prompt=call.prompt, answer=canonical(call.decision).decode(), usage=call.usage))
        return Recording(pin=self.pin, entries=tuple(entries))


class GuidedDesigner:
    """Turn cited criteria into reads. Table expansion is an explicit, optional tool."""

    def __init__(self, decision: Advice):
        self.decision = decision

    async def analyze(self, feature):
        selected = self.decision
        required = {s.ref for s in feature.sources if s.kind == "requirement"} | {o.source for o in feature.objectives}
        refs = [c.source for c in selected.criteria]
        if set(refs) != required or len(refs) != len(required):
            raise rejected("UNGROUNDED_ANALYSIS")
        expected = {
            (o.name, f.name, f.boundary) for o in feature.objectives for f in o.factors if f.boundary is not None
        }
        proposed = {(b.objective, b.factor, b.threshold) for b in selected.boundaries}
        if expected != proposed or len(proposed) != len(selected.boundaries):
            raise rejected("BOUNDARY_CONFLICT")
        if selected.mode not in {"direct", "table"} or (
            selected.mode == "direct" and any(o.factors for o in feature.objectives)
        ):
            raise rejected("INVALID_DESIGN_TOOL")
        return Analysis(
            summary=selected.reason,
            changes=tuple(s.ref for s in feature.sources if s.kind == "change"),
            requirements=tuple(
                Requirement(name=c.source, source=c.source, behavior=c.behavior, risk=c.risk, priority="high")
                for c in selected.criteria
            ),
            questions=(),
        )

    async def propose(self, feature, analysis, feedback):
        if self.decision.mode == "table":
            return await TableDesigner().propose(feature, analysis, feedback)
        rules = {r.source: r for r in analysis.requirements}
        return Proposal(
            cases=tuple(
                Scenario(
                    name=obj.name,
                    requirement=obj.source,
                    title=rules[obj.source].risk,
                    technique="regression",
                    setup="Use the approved subject",
                    action=f"Observe {obj.capability}",
                    expected=rules[obj.source].behavior,
                    capabilities=(obj.capability,),
                    vector=Vector(objective=obj.name, values=()),
                )
                for obj in feature.objectives
            )
        )
