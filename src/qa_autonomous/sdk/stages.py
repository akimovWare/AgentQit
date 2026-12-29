"""Pure QA stage decisions over a single host-verified journal."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, Self, get_args

from pydantic import TypeAdapter, ValidationError, model_validator

from qa_autonomous.sdk.basis import Basis, fresh_bases
from qa_autonomous.sdk.messages import Count, Id, Message, Positive, Text, UniqueJSON, rejected
from qa_runtime.errors import RuntimeFailure

type Stage = Literal["sources", "criteria", "design", "execute", "explore", "audit", "report"]
type Status = Literal["active", "completed", "skipped", "reopened", "resumed"]
_STAGES = get_args(Stage.__value__)


class Step(Message):
    stage: Stage
    reason: Text
    targets: tuple[Id, ...] = ()


class Proposal(UniqueJSON, Message):
    stage: Stage
    check: Id | None
    ref: Id | None = None
    action: Literal["select", "complete", "skip", "revisit"] = "select"
    reason: Text | None = None


class Observation(Basis):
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
        if not self.reason.strip() or (self.status == "reopened" and self.ref is None):
            raise ValueError("Explain each decision and cite a basis for a return")
        if self.ref and self.status not in {"reopened", "completed"}:
            raise ValueError("Only a return or completion can cite a reference")
        return self


class Work(Message):
    """Current verified material and obligations. Missing inputs grant no credit."""

    turn: Count = 0
    active: Stage | None = None
    sources_ready: bool = False
    criteria_ready: bool = False
    design_ready: bool = False
    unread_changes: tuple[Id, ...] = ()
    design_gaps: tuple[Id, ...] = ()
    required: tuple[Id, ...] = ()
    audit_ready: bool = False
    no_target: bool = False
    pending_actions: tuple[Id, ...] = ()


class Refusal(Message):
    proposal: Proposal
    reason: Text


class Decisions(Message):
    outcomes: tuple[Proposal | Refusal, ...]
    priority: Step | None
    events: tuple[StageEvent, ...]

    @property
    def accepted(self) -> tuple[Proposal, ...]:
        return tuple(p for p in self.outcomes if isinstance(p, Proposal))

    @property
    def rejected(self) -> tuple[Refusal, ...]:
        return tuple(p for p in self.outcomes if isinstance(p, Refusal))


@dataclass(frozen=True)
class Progress:
    """Coverage facts shared by journal and feature projections. None means no gap."""

    sources: tuple[str, ...] | None = None
    criteria: tuple[str, ...] | None = None
    unexamined: bool = False
    disputed: tuple[str, ...] = ()
    design: tuple[str, ...] | None = None
    questions: bool = False
    pending: tuple[str, ...] = ()
    observed: bool = False
    gaps: tuple[str, ...] = ()
    passed: tuple[str, ...] = ()
    explored: bool = False
    skip_blocked: bool = False

    def next(self, *, review: bool = False) -> Step:
        if self.sources is not None:
            return Step(stage="sources", reason="Verify missing or changed source revisions", targets=self.sources)
        if self.criteria is not None:
            return Step(
                stage="criteria", reason="Confirm expectations against requirements or contracts", targets=self.criteria
            )
        if self.unexamined:
            return Step(stage="criteria", reason="Confirm unexamined sources")
        if self.pending and not review:
            return Step(stage="execute", reason="Collect independent observations", targets=self.pending)
        if review or not self.observed:
            if self.disputed:
                return Step(stage="criteria", reason="Resolve disputed expectations", targets=self.disputed)
            if self.design is not None:
                return Step(stage="design", reason="Bind mandatory checks to confirmed criteria", targets=self.design)
            if self.questions:
                return Step(stage="criteria", reason="Resolve open questions")
        if review and self.gaps:
            return Step(stage="design", reason="Resolve evidence gaps", targets=self.gaps)
        if not self.explored and self.passed:
            return Step(
                stage="explore", reason="Investigate an adjacent risk or explain the omission", targets=self.passed
            )
        if review:
            return Step(stage="report", reason="All mandatory checks have conclusive evidence")
        return Step(stage="audit", reason="Check coverage against host evidence")

    def skip_exploration(self, reason: str) -> None:
        if not reason.strip() or len(reason) > 480:
            raise rejected("EXPLORATION_REASON_REQUIRED")
        if self.next(review=True).stage != "explore" or self.skip_blocked:
            raise rejected("EXPLORATION_NOT_READY")


def select(proposal: Proposal, step: Step, *, visited: bool, bases: Iterable[str]) -> Step:
    """Check a planner's target or justified return against the host's available step."""
    stage, check, ref = proposal.stage, proposal.check, proposal.ref
    if stage in {"audit", "report"}:
        raise rejected("HOST_DECISION_REQUIRED")
    if proposal.action not in {"select", "revisit"}:
        raise rejected("STEP_NOT_AVAILABLE")
    if ref is not None and ref not in bases:
        raise rejected("FRESH_BASIS_REQUIRED")
    if not ref and (proposal.action == "revisit" or (stage == "explore" and visited)):
        raise rejected("FRESH_BASIS_REQUIRED")
    if ref:
        if stage not in {"design", "explore"} or step.stage not in {"criteria", "audit", "report", "explore"}:
            raise rejected("STEP_NOT_AVAILABLE")
    elif stage != step.stage or (check not in step.targets if check else bool(step.targets)):
        raise rejected("STEP_NOT_AVAILABLE")
    reason = proposal.reason or (f"Investigate {ref}" if ref else step.reason)
    return Step(stage=stage, targets=(check,) if check else (), reason=reason)


@dataclass(frozen=True)
class State:
    revision: str
    budget: int
    work: Work
    position: int
    active: Stage | None
    observations: tuple[Observation, ...]
    decisions: tuple[StageEvent, ...]
    progress: Progress

    @property
    def statuses(self) -> dict[Stage, str]:
        statuses = dict.fromkeys(_STAGES, "pending")
        statuses.update((event.stage, event.status) for event in self.decisions)
        if self.active and statuses[self.active] != "reopened":
            statuses[self.active] = "active"
        return statuses

    def bases(self, stage: Stage, check: str | None) -> tuple[str, ...]:
        after = next((e.order for e in self.decisions if e.stage == stage), None)
        return fresh_bases(self.observations, check=check, revision=self.revision, after=after)

    def next(self) -> Step:
        if not self.budget:
            return Step(stage="report", reason="BUDGET_EXHAUSTED")
        step = self.progress.next()
        if step.stage == "audit":
            review = self.progress.next(review=True)
            if review.stage != "report" or self.work.audit_ready:
                step = review
        if self.active and self.statuses[self.active] == "reopened" and step.stage != "sources":
            event = next(e for e in self.decisions if e.stage == self.active)
            return Step(stage=event.stage, reason=event.reason, targets=(event.check,) if event.check else ())
        return step

    def _event(
        self,
        stage: Stage,
        status: Status,
        reason: str,
        *,
        check: str | None = None,
        ref: str | None = None,
    ) -> StageEvent:
        return StageEvent(
            stage=stage,
            status=status,
            reason=reason,
            check=check,
            ref=ref,
            revision=self.revision,
            order=self.position + 1,
            turn=self.work.turn,
        )

    def start(self) -> StageEvent | None:
        step = self.next()
        if step.stage == self.active:
            return None
        status = "active" if self.statuses[step.stage] == "pending" else "resumed"
        return self._event(step.stage, status, step.reason)

    def finish(self, reason: str, *, ref: str | None = None) -> StageEvent:
        stage = self.active
        if not reason.strip() or len(reason) > 500:
            raise rejected("REASON_REQUIRED")
        if not stage or (not self.budget and stage != "report"):
            raise rejected("STEP_NOT_AVAILABLE")
        work = self.work
        ready = {
            "sources": work.sources_ready and not work.unread_changes,
            "criteria": work.criteria_ready and not self.progress.questions,
            "design": work.design_ready and not work.design_gaps,
            "execute": bool(work.required) and not self.progress.pending,
            "explore": bool(self.progress.passed) and not self.progress.questions and not self.progress.gaps,
            "audit": work.audit_ready,
            "report": self.next().stage == "report",
        }
        if not ready[stage]:
            raise rejected("OPEN_OBLIGATIONS")
        if ref and not any(o.ref == ref for o in self.observations):
            raise rejected("UNKNOWN_EVIDENCE")
        return self._event(stage, "completed", reason, ref=ref)

    def propose(self, proposal: Proposal) -> Decisions:
        return self.decide((proposal,))

    def decide(self, proposals: Iterable[Proposal]) -> Decisions:
        outcomes = []
        events = []
        accepted = set()
        priority = None
        step = self.next()
        for proposal in proposals:
            stage, reason = proposal.stage, proposal.reason
            try:
                if stage in accepted:
                    raise rejected("DUPLICATE_PROPOSAL")
                if len(events) >= self.budget:
                    raise rejected("BUDGET_EXHAUSTED")
                if stage in {"audit", "report"}:
                    raise rejected("HOST_DECISION_REQUIRED")
                if reason is not None and not reason.strip():
                    raise rejected("REASON_REQUIRED")
                if proposal.action in {"complete", "skip"}:
                    if proposal.ref or proposal.check or stage != self.active:
                        raise rejected("STEP_NOT_AVAILABLE")
                    if proposal.action == "skip":
                        if stage != "explore":
                            raise rejected("SKIP_NOT_AVAILABLE")
                        self.progress.skip_exploration(reason or "")
                        event = self._event(stage, "skipped", reason)
                    else:
                        event = self.finish(reason or "")
                else:
                    choice = select(
                        proposal,
                        step,
                        visited=any(e.stage == stage and e.status != "active" for e in self.decisions),
                        bases=self.bases(stage, proposal.check),
                    )
                    event = self._event(
                        stage,
                        "reopened" if proposal.ref else "active",
                        choice.reason,
                        check=proposal.check,
                        ref=proposal.ref,
                    )
                    if proposal.ref and priority is None:
                        priority = choice
            except RuntimeFailure as error:
                outcomes.append(Refusal(proposal=proposal, reason=error.code))
                continue
            accepted.add(stage)
            outcomes.append(proposal)
            events.append(event.model_copy(update={"order": self.position + len(events) + 1}))
        return Decisions(outcomes=tuple(outcomes), priority=priority, events=tuple(events))


_EMPTY = Work()


def project(events: Iterable[Observation | StageEvent], *, revision: str, budget: int, work: Work = _EMPTY) -> State:
    """Fold verified events once. Preserve ordering, including ineligible occurrences."""
    try:
        TypeAdapter(Id).validate_python(revision, strict=True)
        TypeAdapter(Count).validate_python(budget, strict=True)
    except ValidationError:
        raise rejected("INVALID_STAGE_INPUT", "Supply the confirmed revision and remaining budget.") from None
    latest = {}
    observations = []
    position = turn = 0
    seen = set()
    verified = {}
    questions = False
    active = None
    for event in events:
        if (
            not isinstance(event, (Observation, StageEvent))
            or event.order <= position
            or not turn <= event.turn <= work.turn
        ):
            raise rejected("INVALID_STAGE_HISTORY", "Supply a complete ordered journal through the current turn.")
        position, turn = event.order, event.turn
        if isinstance(event, StageEvent):
            if event.revision == revision:
                latest[event.stage] = event
                if event.status in {"active", "reopened", "resumed"}:
                    active = event.stage
                elif active == event.stage:
                    active = None
            continue
        if event.ref in seen:
            raise rejected("DUPLICATE_EVIDENCE")
        seen.add(event.ref)
        if event.revision != revision or not event.eligible:
            continue
        if event.kind == "question":
            questions = True
            if event.turn == work.turn:
                continue
        if event.role == "verification":
            for target in event.verifies or (event.check,):
                verified[target] = event.order
        observations.append(event)
    missing = tuple(check for check in work.required if check not in verified)
    design = work.design_gaps if work.design_gaps or not work.design_ready or not work.required else None
    exploration = latest.get("explore")
    explored = bool(
        exploration
        and exploration.status in {"completed", "skipped"}
        and exploration.order >= max(verified.values(), default=0)
    )
    progress = Progress(
        sources=work.unread_changes if work.unread_changes or not work.sources_ready else None,
        criteria=None if work.criteria_ready else (),
        design=design,
        questions=questions,
        pending=missing if work.design_ready else (),
        observed=bool(verified) and design is None,
        gaps=missing,
        passed=tuple(verified),
        explored=explored,
    )
    return State(
        revision, budget, work, position, work.active or active, tuple(observations), tuple(latest.values()), progress
    )
