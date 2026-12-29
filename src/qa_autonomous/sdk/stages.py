"""Pure QA stage decisions over a single host-verified journal."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, Self, get_args

from pydantic import TypeAdapter, ValidationError, model_validator

from qa_autonomous.sdk.basis import Basis, fresh_bases
from qa_autonomous.sdk.messages import Count, Id, Message, Positive, Text, UniqueJSON, rejected
from qa_runtime.errors import RuntimeFailure

type Stage = Literal["sources", "criteria", "design", "execute", "explore", "audit", "report"]
type Status = Literal["active", "completed", "skipped", "reopened", "resumed", "needs_decision", "facts_only"]
_STAGES = get_args(Stage.__value__)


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
    design_ready: bool = False
    unread_changes: tuple[Id, ...] = ()
    design_gaps: tuple[Id, ...] = ()
    required: tuple[Id, ...] = ()
    audit_ready: bool = False
    no_target: bool = False
    pending_actions: tuple[Id, ...] = ()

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
        if stage not in {"criteria", "design", "execute", "explore"} or step.stage == "sources":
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
    latest: Mapping[Stage, StageEvent]
    progress: Progress
    facts_only: frozenset[Stage]

    @property
    def statuses(self) -> dict[Stage, str]:
        statuses = dict.fromkeys(_STAGES, "pending")
        statuses.update((stage, event.status) for stage, event in self.latest.items())
        if self.active and self.active not in self.latest:
            statuses[self.active] = "active"
        return statuses

    def bases(self, stage: Stage, check: str | None) -> tuple[str, ...]:
        boundary = self.latest.get(stage)
        if not boundary:
            return ()
        available = (o for o in self.observations if o.kind != "question" or o.turn < self.work.turn)
        return fresh_bases(available, check=check, revision=self.revision, after=boundary.order)

    def next(self) -> Step:
        if not self.budget:
            return Step(stage="report", reason="BUDGET_EXHAUSTED")
        step = self.progress.next()
        if step.stage == "sources":
            return step
        current = self.latest.get(self.active)
        if current and current.status == "reopened":
            return current.step()
        if step.stage == "audit":
            review = self.progress.next(review=True)
            audit = self.latest.get("audit")
            if review.stage != "report":
                return review
            if (
                self.work.audit_ready
                and audit
                and audit.status == "completed"
                and all(e.order <= audit.order for e in self.latest.values() if e.stage != "report")
            ):
                return Step(stage="report", reason="No applicable test target") if self.work.inapplicable else review
        return step

    def _event(
        self, stage: Stage, status: Status, reason: str, *, check: str | None = None, ref: str | None = None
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
        status = "resumed" if step.stage in self.latest else "active"
        return self._event(step.stage, status, step.reason)

    def finish(
        self, reason: str, *, ref: str | None = None, status: Literal["completed", "needs_decision"] = "completed"
    ) -> StageEvent:
        stage, work = self.active, self.work
        if not reason.strip() or len(reason) > 500:
            raise rejected("REASON_REQUIRED")
        if not stage or self.statuses[stage] in {"completed", "skipped"}:
            raise rejected("STEP_NOT_AVAILABLE")
        if status == "needs_decision" and ref is None:
            return self._event(stage, status, reason)
        if status != "completed":
            raise rejected("INVALID_STAGE_OUTCOME")
        if ref and not any(o.ref == ref and o.eligible for o in self.observations):
            raise rejected("UNKNOWN_EVIDENCE")
        if stage == "report":
            if self.next().stage != "report":
                raise rejected("OPEN_OBLIGATIONS")
        elif self.progress.sources is not None:
            raise rejected("MATERIAL_UNAVAILABLE")
        elif stage in {"design", "execute", "explore"} and not (work.required or work.no_target):
            raise rejected("NO_CHECKS")
        elif work.pending_actions:
            raise rejected("OPEN_OBLIGATIONS")
        elif not self._ready(stage):
            if stage == "explore":
                return self._event(stage, "needs_decision", "NOT_VERIFIED")
            raise rejected("OPEN_OBLIGATIONS")
        return self._event(stage, "completed", reason, ref=ref)

    def _ready(self, stage: Stage) -> bool:
        work, progress = self.work, self.progress
        if stage == "sources":
            return True
        if stage == "audit":
            return work.audit_ready
        if work.inapplicable:
            return not progress.questions
        if stage == "explore":
            boundary = self.latest.get("explore")
            return bool(progress.passed) and any(
                o.stage == "explore" and (not boundary or o.order > boundary.order) for o in self.observations
            )
        if not work.criteria_ready or progress.questions:
            return False
        if stage == "criteria":
            return True
        if not work.design_ready or work.design_gaps:
            return False
        return stage == "design" or not progress.pending

    def _skip(self, stage: Stage, reason: str) -> StageEvent:
        progress = self.progress
        if progress.questions and stage in {"audit", "report"}:
            raise rejected("OPEN_OBLIGATIONS")
        if stage == "report":
            return self._event(stage, "facts_only", reason)
        if stage == "audit":
            if progress.skip_blocked or progress.next(review=True).stage not in {"explore", "report"}:
                raise rejected("OPEN_OBLIGATIONS")
            return self._event(stage, "facts_only", reason)
        if stage == "explore":
            if (
                self.active not in {"execute", "explore", "audit"}
                or progress.explored
                or self.statuses[stage] == "reopened"
            ):
                raise rejected("SKIP_NOT_AVAILABLE")
            progress.skip_exploration(reason)
        elif not (
            stage in {"design", "execute"}
            and self.work.inapplicable
            and not progress.questions
            and self.statuses[stage] not in {"completed", "skipped"}
        ):
            raise rejected("SKIP_NOT_AVAILABLE")
        return self._event(stage, "skipped", reason)

    def _accept(self, proposal: Proposal) -> StageEvent:
        stage, reason = proposal.stage, proposal.reason
        if reason is not None and not reason.strip():
            raise rejected("REASON_REQUIRED")
        if proposal.action == "skip":
            if proposal.ref or proposal.check or not reason:
                raise rejected("SKIP_REASON_REQUIRED")
            return self._skip(stage, reason)
        if stage in {"audit", "report"}:
            raise rejected("HOST_DECISION_REQUIRED")
        if proposal.action in {"complete", "needs_decision"}:
            if proposal.check or proposal.ref or stage != self.active:
                raise rejected("STEP_NOT_AVAILABLE")
            status = "completed" if proposal.action == "complete" else "needs_decision"
            return self.finish(reason or "", status=status)
        if not self.budget:
            raise rejected("BUDGET_EXHAUSTED")
        status = self.statuses[stage]
        if status in {"completed", "skipped"} and not proposal.ref:
            raise rejected("FRESH_BASIS_REQUIRED")
        bases = self.bases(stage, proposal.check) if proposal.ref else ()
        choice = select(proposal, self.next(), visited=status == "reopened", bases=bases)
        return self._event(
            stage, "reopened" if proposal.ref else "active", choice.reason, check=proposal.check, ref=proposal.ref
        )

    def propose(self, proposal: Proposal) -> Decisions:
        return self.decide((proposal,))

    def decide(self, proposals: Iterable[Proposal]) -> Decisions:
        """Evaluate one turn. A justified return replaces earlier competing choices."""
        outcomes = []
        events = {}
        priority = None
        for proposal in proposals:
            try:
                if proposal.stage in events:
                    raise rejected("DUPLICATE_PROPOSAL")
                if priority and proposal.stage not in {"audit", "report"}:
                    raise rejected("REVISIT_PENDING")
                event = self._accept(proposal)
            except RuntimeFailure as error:
                outcomes.append(Refusal(proposal=proposal, reason=error.code))
                continue
            if event.status == "reopened":
                priority = event.step()
                outcomes = [
                    p
                    if isinstance(p, Refusal) or p.stage in {"audit", "report"}
                    else Refusal(proposal=p, reason="SUPERSEDED_BY_REVISIT")
                    for p in outcomes
                ]
                events = {k: v for k, v in events.items() if v.status == "facts_only"}
            outcomes.append(proposal)
            events[event.stage] = event
        ordered = tuple(e.model_copy(update={"order": i}) for i, e in enumerate(events.values(), self.position + 1))
        return Decisions(
            outcomes=tuple(outcomes),
            priority=priority,
            events=ordered,
            facts_only=self.facts_only.union(e.stage for e in ordered if e.status == "facts_only"),
        )


_EMPTY = Work()
_REVISION = TypeAdapter(Id)
_BUDGET = TypeAdapter(Count)


def project(events: Iterable[Observation | StageEvent], *, revision: str, budget: int, work: Work = _EMPTY) -> State:
    """Fold verified events once. Preserve ordering, including ineligible occurrences."""
    try:
        _REVISION.validate_python(revision, strict=True)
        _BUDGET.validate_python(budget, strict=True)
    except ValidationError:
        raise rejected("INVALID_STAGE_INPUT", "Supply the confirmed revision and remaining budget.") from None
    latest = {}
    observations = {}
    position = turn = 0
    active = None
    resumed = {}
    facts_only = set()
    for event in events:
        if (
            not isinstance(event, (Observation, StageEvent))
            or event.order <= position
            or not turn <= event.turn <= work.turn
            or not event.revision
        ):
            raise rejected("INVALID_STAGE_HISTORY", "Supply a complete ordered journal through the current turn.")
        position, turn = event.order, event.turn
        if isinstance(event, Observation):
            if event.ref in observations:
                raise rejected("DUPLICATE_EVIDENCE")
            observations[event.ref] = event
        elif event.revision == revision:
            if event.status == "facts_only":
                facts_only.add(event.stage)
                continue
            event.verify_reference(observations, latest.get(event.stage))
            latest[event.stage] = event
            if event.status in {"resumed", "reopened"}:
                resumed[event.stage] = event.order
            if event.status in {"active", "reopened", "resumed"}:
                active = event.stage
            elif active == event.stage:
                active = None
    current = tuple(o for o in observations.values() if o.revision == revision)
    progress = _coverage(work, current, latest, resumed)
    return State(
        revision,
        budget,
        work,
        position,
        active or work.active,
        current,
        MappingProxyType(latest),
        progress,
        frozenset(facts_only),
    )


def _coverage(
    work: Work, observations: tuple[Observation, ...], latest: dict[Stage, StageEvent], resumed: dict[Stage, int]
) -> Progress:
    questions = [o for o in observations if o.eligible and o.kind == "question"]
    if work.unread_changes or not work.sources_ready:
        return Progress(sources=work.unread_changes, questions=bool(questions))
    if work.inapplicable and not questions:
        return Progress()
    verified = {
        target: o.order
        for o in observations
        if o.eligible and o.role == "verification"
        for target in o.verifies or (o.check,)
    }
    missing = tuple(check for check in work.required if check not in verified)
    design = work.design_gaps if work.design_gaps and "design" not in resumed else None
    if not work.design_ready or not work.required:
        design = work.design_gaps
    exploration = latest.get("explore")
    explored = bool(
        exploration
        and exploration.status in {"completed", "skipped"}
        and exploration.order >= max(verified.values(), default=0)
        and (exploration.status != "skipped" or exploration.order > resumed.get("execute", 0))
    )
    follow_up = tuple(o.ref for o in questions if o.stage == "explore")
    pending = tuple(dict.fromkeys((*missing, *work.pending_actions, *follow_up)))
    return Progress(
        criteria=None if work.criteria_ready else (),
        design=design,
        questions=bool(questions),
        pending=pending if work.design_ready else (),
        observed=bool(verified) and design is None,
        gaps=missing,
        passed=tuple(k for k in work.required if k in verified),
        explored=explored,
        skip_blocked=bool(pending or work.design_gaps),
    )
