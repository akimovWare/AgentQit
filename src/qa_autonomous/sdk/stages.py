"""Pure QA stage decisions over a single host-verified journal."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from qa_autonomous.sdk._stage_projection import Projection as _Projection
from qa_autonomous.sdk._stage_projection import reread as reread
from qa_autonomous.sdk.basis import RefKind, fresh_bases
from qa_autonomous.sdk.messages import Count, Id, rejected
from qa_autonomous.sdk.stage_contracts import (
    Decisions,
    Observation,
    Proposal,
    Refusal,
    Stage,
    StageEvent,
    Status,
    Step,
    Turn,
    Work,
)
from qa_autonomous.sdk.stage_contracts import GapReason as GapReason
from qa_autonomous.sdk.stage_contracts import ReturnReason as ReturnReason
from qa_autonomous.sdk.stage_contracts import SkipReason as SkipReason
from qa_autonomous.sdk.stage_contracts import skip_reason as skip_reason
from qa_runtime.errors import RuntimeFailure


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


def restore_selection(step: Step, selected: Step | None) -> Step:
    """A selection narrows only currently available work. Later receipts release it."""
    if selected and selected.stage == step.stage and selected.targets and selected.targets[0] in step.targets:
        return selected
    return step


def _check_reason(reason: str | None) -> None:
    if reason is not None and not reason.strip():
        raise rejected("REASON_REQUIRED")


def select(proposal: Proposal, step: Step, *, visited: bool, bases: Iterable[str], pending: bool = False) -> Step:
    """Check a planner's target or justified return against the host's available step."""
    stage, check, ref = proposal.stage, proposal.check, proposal.ref
    _check_reason(proposal.reason)
    if stage in {"audit", "report"}:
        raise rejected("HOST_DECISION_REQUIRED")
    if proposal.action not in {"select", "revisit"}:
        raise rejected("STEP_NOT_AVAILABLE")
    if stage == "execute" and check is None and (ref or proposal.action == "revisit"):
        raise rejected("EXECUTION_TARGET_REQUIRED")
    if ref is not None and ref not in bases:
        raise rejected("FRESH_BASIS_REQUIRED")
    if pending and reread(stage, check, ref):
        raise rejected("RECHECK_PENDING", "Wait for a new observation on this check before requesting another read.")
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
class State(_Projection):
    """Choose work and issue decisions from the immutable journal projection."""

    @cached_property
    def progress(self) -> Progress:
        return _coverage(self)

    def bases(self, stage: Stage, check: str | None, *, kind: RefKind | None = None) -> tuple[str, ...]:
        boundary = self.latest.get(stage)
        if not boundary or (stage == "execute" and check is None):
            return ()
        refs = self.observations.keys()
        if self.work.visible_refs is not None:
            refs = refs & self.work.visible_refs
        visible = (self.observations[key] for key in refs)
        available = (o for o in visible if o.kind != "question" or o.turn < self.work.turn)
        return fresh_bases(available, check=check, revision=self.revision, after=boundary.order, kind=kind)

    def next(self) -> Step:
        if not self.budget:
            return Step(stage="report", reason="BUDGET_EXHAUSTED")
        step = self.progress.next()
        audit = self.latest.get("audit")
        reviewed = (
            self.work.audit_ready
            and audit
            and all(e.order <= audit.order for e in self.latest.values() if e.stage != "report")
        )
        if step.stage == "sources":
            if reviewed and audit.status == "needs_decision" and not self.work.unread_changes:
                return Step(stage="report", reason=audit.reason)
            return step
        if self.active == "explore" and self.work.pending_actions and not self._new_question:
            return Step(stage="explore", reason="Await the exploratory observations")
        current = self.latest.get(self.active)
        if (
            current
            and current.status == "reopened"
            and (current.stage != "execute" or current.check not in self.verified)
        ):
            return current.step()
        if current and current.status == "active":
            step = restore_selection(step, current.step())
        if step.stage == "audit":
            if self.work.has_plan and not self.progress.explored and (self.work.blocked or self.work.inapplicable):
                return Step(stage="explore", reason="Record an exploration outcome or its limitation")
            review = self.progress.next(review=True)
            if review.stage != "report":
                return review
            if reviewed and audit.status == "completed":
                if self.work.inapplicable:
                    return Step(stage="report", reason="No applicable test target")
                if self.work.blocked or self.work.design_gaps or "needs_decision" in self.statuses.values():
                    return Step(stage="report", reason="Report unresolved obligations")
                return review
        return step

    def _event(
        self,
        stage: Stage,
        status: Status,
        reason: str,
        *,
        check: str | None = None,
        ref: str | None = None,
        ref_kind: RefKind | None = None,
        order: int | None = None,
    ) -> StageEvent:
        return StageEvent(
            stage=stage,
            status=status,
            reason=reason,
            check=check,
            ref=ref,
            ref_kind=ref_kind,
            revision=self.revision,
            order=order or self.position + 1,
            turn=self.work.turn,
        )

    def start(self) -> StageEvent | None:
        step = self.next()
        if step.stage == self.active:
            return None
        return self._start(step)

    def _start(self, step: Step, order: int | None = None) -> StageEvent:
        status = "resumed" if step.stage in self.latest else "active"
        return self._event(step.stage, status, step.reason, order=order)

    def finish(
        self, reason: str, *, ref: str | None = None, status: Literal["completed", "needs_decision"] = "completed"
    ) -> StageEvent:
        return self._finish(self.active, reason, status, ref)

    def _finish(self, stage: Stage | None, reason: str, status: Status, ref: str | None = None) -> StageEvent:
        work = self.work
        if not reason.strip() or len(reason) > 500:
            raise rejected("REASON_REQUIRED")
        if not stage or self._status(stage) in {"completed", "skipped"}:
            raise rejected("STEP_NOT_AVAILABLE")
        if status == "needs_decision" and ref is None:
            return self._event(stage, status, reason)
        if status != "completed":
            raise rejected("INVALID_STAGE_OUTCOME")
        if ref and (ref not in self.observations or not self.observations[ref].eligible):
            raise rejected("UNKNOWN_EVIDENCE")
        if stage == "report":
            if self.next().stage != "report":
                raise rejected("OPEN_OBLIGATIONS")
        elif stage == "audit" and work.audit_ready and not work.sources_ready and not work.unread_changes:
            return self._event(stage, "needs_decision", f"Materials unavailable. {reason}"[:500])
        elif self.progress.sources is not None and (
            stage not in {"criteria", "design"} or not self._ready(stage) or (stage == "design" and not work.required)
        ):
            raise rejected("MATERIAL_UNAVAILABLE")
        elif stage in {"design", "execute", "explore"} and not (work.required or work.no_target):
            raise rejected("NO_CHECKS")
        elif work.pending_actions and stage not in _PLAN and not (stage == "explore" and self._new_question):
            raise rejected("OPEN_OBLIGATIONS")
        elif not self._ready(stage):
            if stage == "explore":
                return self._event(stage, "needs_decision", "NOT_VERIFIED")
            raise rejected("OPEN_OBLIGATIONS")
        if stage == "explore" and self._discovery and self._discovery.eligible:
            ref = self._discovery.ref
        return self._event(stage, "completed", reason, ref=ref)

    def _ready(self, stage: Stage) -> bool:
        work, progress = self.work, self.progress
        if stage == "sources":
            return progress.sources is None
        if stage == "audit":
            return work.audit_ready
        if stage == "explore":
            return bool(self._discovery and (progress.passed or self._new_question))
        if work.inapplicable:
            return not progress.questions
        if not work.criteria_ready:
            return False
        if stage == "criteria":
            return True
        if not work.has_plan or not work.required or not work.design_ready or work.design_gaps:
            return False
        return stage == "design" or not (work.blocked or progress.pending or progress.questions)

    @cached_property
    def _discovery(self) -> Observation | None:
        boundary = self.latest.get("explore")
        found = None
        checks = set()
        for observation in reversed(self.observations.values()):
            recent = not boundary or observation.order > boundary.order
            if recent and observation.stage == "explore":
                found = found or observation
                if observation.kind == "fact":
                    checks.add(observation.check)
            if (
                observation.kind == "question"
                and observation.eligible
                and ((recent and observation.stage == "explore") or observation.check in checks)
            ):
                return observation
        return found

    @property
    def _new_question(self) -> bool:
        return bool(self._discovery and self._discovery.kind == "question" and self._discovery.eligible)

    def _skip(self, stage: Stage, reason: str) -> StageEvent:
        progress = self.progress
        if stage in {"audit", "report"}:
            if progress.questions or (
                stage == "audit"
                and (progress.skip_blocked or progress.next(review=True).stage not in {"explore", "report"})
            ):
                raise rejected("OPEN_OBLIGATIONS")
            return self._event(stage, "facts_only", reason)
        if stage == "explore":
            if (
                self.active not in {"execute", "explore", "audit"}
                or progress.explored
                or self._status(stage) == "reopened"
            ):
                raise rejected("SKIP_NOT_AVAILABLE")
            progress.skip_exploration(reason)
        else:
            covered = stage == "criteria" and self.work.criteria_ready
            inapplicable = stage in {"design", "execute"} and self.work.inapplicable and not progress.questions
            if not (covered or inapplicable) or self._status(stage) in {"completed", "skipped"}:
                raise rejected("SKIP_NOT_AVAILABLE")
        return self._event(stage, "skipped", reason)

    def _accept(self, proposal: Proposal, *, planning: bool) -> StageEvent:
        stage, reason = proposal.stage, proposal.reason
        if planning and stage in {"execute", "explore"} and proposal.action in {"select", "revisit"}:
            raise rejected("STEP_NOT_AVAILABLE")
        if proposal.action == "skip":
            _check_reason(reason)
            if proposal.ref or proposal.check or not reason:
                raise rejected("SKIP_REASON_REQUIRED")
            return self._skip(stage, reason)
        if stage in {"audit", "report"}:
            raise rejected("HOST_DECISION_REQUIRED")
        if proposal.action in {"complete", "needs_decision"}:
            if proposal.check or proposal.ref or (stage != self.active and not (planning and stage in _PLAN)):
                raise rejected("STEP_NOT_AVAILABLE")
            status = "completed" if proposal.action == "complete" else "needs_decision"
            return self._finish(stage, reason or "", status)
        if not self.budget:
            raise rejected("BUDGET_EXHAUSTED")
        status = self._status(stage)
        if status in {"completed", "skipped"} and not proposal.ref:
            raise rejected("FRESH_BASIS_REQUIRED")
        bases = self.bases(stage, proposal.check, kind=proposal.ref_kind) if proposal.ref else ()
        last = self.latest.get(stage)
        visited = status == "reopened" or bool(last and last.status == "active" and last.check)
        choice = select(proposal, self.next(), visited=visited, bases=bases, pending=proposal.check in self.rechecks)
        reason = choice.reason
        if proposal.ref and not proposal.ref_kind and self.observations[proposal.ref].kind == "question":
            reason = f"New question {proposal.ref}. {reason}"[:500]
        return self._event(
            stage,
            "reopened" if proposal.ref else "active",
            reason,
            check=proposal.check,
            ref=proposal.ref,
            ref_kind=proposal.ref_kind,
        )

    def plan(self, proposals: Iterable[Proposal] = ()) -> Decisions:
        """Save decisions on verified materials without starting execution."""
        outcomes, choices, priority = self._decide(proposals, planning=True)
        if not priority:
            choices = self._plan_events(choices)
        events = self._ordered(choices.values())
        return Decisions(
            outcomes=outcomes,
            priority=priority,
            events=events,
            facts_only=self.facts_only.union(e.stage for e in events if e.status == "facts_only"),
        )

    def _decide(
        self, proposals: Iterable[Proposal], *, planning: bool
    ) -> tuple[tuple[Proposal | Refusal, ...], dict[Stage, StageEvent], Step | None]:
        """Evaluate one turn. A justified return replaces earlier competing choices."""
        outcomes = []
        events = {}
        priority = None
        if isinstance(proposals, (Decisions, Proposal, Mapping, str, bytes)):
            raise rejected("INVALID_PROPOSAL", "Pass a sequence of planner proposals.")
        for proposal in proposals:
            if not isinstance(proposal, Proposal):
                raise rejected("INVALID_PROPOSAL", "Only planner proposals can select work.")
            try:
                if proposal.stage in events:
                    raise rejected("DUPLICATE_PROPOSAL")
                if priority and proposal.stage not in {"audit", "report"}:
                    raise rejected("REVISIT_PENDING")
                event = self._accept(proposal, planning=planning)
            except RuntimeFailure as error:
                outcomes.append(Refusal(proposal=proposal, reason=error.code))
                continue
            if event.status == "reopened":
                priority = event.step()
                for i, prior in enumerate(outcomes):
                    if isinstance(prior, Proposal) and events[prior.stage].status != "facts_only":
                        outcomes[i] = Refusal(proposal=prior, reason="SUPERSEDED_BY_REVISIT")
                        del events[prior.stage]
            outcomes.append(proposal)
            events[event.stage] = event
        return tuple(outcomes), events, priority

    def _ordered(self, events: Iterable[StageEvent]) -> tuple[StageEvent, ...]:
        return tuple(
            e if e.order == i else e.model_copy(update={"order": i}) for i, e in enumerate(events, self.position + 1)
        )

    def _plan_events(self, choices: dict[Stage, StageEvent]) -> dict[Stage, StageEvent]:
        events = {}
        for stage, reason in _PLAN.items():
            previous = self._status(stage)
            if stage in choices:
                events[stage] = choices[stage]
            elif previous in {"completed", "skipped"} or (stage == "design" and self.work.inapplicable):
                continue
            elif self._ready(stage):
                events[stage] = self._event(stage, "completed", reason)
            elif stage == "sources" and not self.work.unread_changes and previous != "needs_decision":
                events[stage] = self._event(stage, "needs_decision", "MATERIAL_UNAVAILABLE")
        return events | choices

    def advance(self, proposals: Iterable[Proposal] = (), *, finish: bool = False, classify: bool = False) -> Turn:
        """Check the current response against this state and issue one ordered event sequence."""
        outcomes, choices, priority = self._decide(proposals, planning=False)
        if not priority and self.active not in choices and (outcome := self._outcome(finish)):
            choices = {outcome.stage: outcome, **choices}
        events = self._ordered(choices.values())

        state = self._after(events)
        step = state.next()
        rejected_selection = any(
            isinstance(r, Refusal) and r.proposal.action in {"select", "revisit"} for r in outcomes
        )
        review = False
        if priority and not classify:
            step = priority
        elif rejected_selection and not any(e.status == "active" for e in events) and step.targets:
            step = Step(stage=step.stage, reason="Selection refused")
        elif state._requires_review(step.stage, finish, classify):
            review = True
            step = Step(stage="audit", reason="Review the requested conclusion against the journal")
            if self.work.has_plan and not state.progress.explored:
                events += (state._event("explore", "needs_decision", "NOT_VERIFIED"),)
        elif classify or (self.active == "audit" and step.stage == "audit"):
            step = Step(stage="report", reason="FINISH_REQUIRED")

        if step.stage != state.active and not any(
            e.stage == step.stage and e.status == "needs_decision" for e in events
        ):
            events += (state._start(step, self.position + len(events) + 1),)
        return Turn(
            outcomes=outcomes,
            events=events,
            priority=priority,
            facts_only=state.facts_only,
            next=step,
            review_required=review,
        )

    def _requires_review(self, stage: Stage, finish: bool, classify: bool) -> bool:
        if self.work.pending_actions or self.work.unread_changes or self.progress.questions:
            return False
        if (
            not self.work.has_plan
            and (classify or self.active == "audit")
            and any(o.role == "finding" and o.eligible for o in self.observations.values())
        ):
            return True
        if not finish or self.progress.pending:
            return False
        if stage == "sources":
            return self._status(stage) == "needs_decision"
        return stage in {"audit", "report"} or (stage == "explore" and (classify or not self.budget))

    def _outcome(self, finish: bool) -> StageEvent | None:
        stage = self.active
        if stage == "sources" and not self.work.sources_ready and not self.work.unread_changes:
            return self.finish("MATERIAL_UNAVAILABLE", status="needs_decision")
        if self.progress.sources is not None:
            return None
        if self.work.pending_actions and stage not in _PLAN and not (stage == "explore" and self._new_question):
            return None
        if stage in _PLAN:
            if self._ready(stage):
                return self.finish(_PLAN[stage])
            if self._status(stage) in {"resumed", "reopened"}:
                return self.finish("INSUFFICIENT_INFORMATION", status="needs_decision")
        if stage == "execute":
            if self.progress.questions or self.progress.pending:
                return None
            if self.work.blocked:
                return self.finish("MATERIAL_UNAVAILABLE", status="needs_decision")
            if not self.work.required:
                return self.finish("NO_CHECKS", status="needs_decision")
            if self._ready(stage):
                return self.finish("Required checks have verified observations")
        if stage == "explore":
            if not (discovery := self._discovery):
                return self.finish("NOT_VERIFIED", status="needs_decision") if finish else None
            reason = "Exploratory observation"
            if discovery.kind == "question":
                entry = self.latest.get("explore")
                reason = "Reopened question" if entry and discovery.order < entry.order else "New question"
            return self.finish(reason, ref=discovery.ref if discovery.eligible else None)
        return None


_PLAN = {
    "sources": "Verified source revisions",
    "criteria": "Confirmed expectations",
    "design": "Bound checks to the plan",
}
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
    return State._restore(events, revision=revision, budget=budget, work=work)


def _coverage(state: _Projection) -> Progress:
    work, verified = state.work, state.verified
    questions = [o for o in state.observations.values() if o.eligible and o.kind == "question"]
    if work.unread_changes or not work.sources_ready:
        return Progress(sources=work.unread_changes, questions=bool(questions))
    blocked = set(work.blocked)
    actionable = tuple(k for k in work.required if k not in verified and k not in blocked)
    uncovered = tuple(k for k in work.design_gaps if k not in blocked)
    unbound = work.has_plan and not work.inapplicable and not (work.design_ready or work.design_gaps or work.blocked)
    design = uncovered if (unbound or uncovered) and "design" not in state.resumed else None
    exploration = state.latest.get("explore")
    explored = bool(
        exploration
        and exploration.status in {"completed", "skipped", "needs_decision"}
        and exploration.order >= max(verified.values(), default=0)
        and exploration.order > state.resumed.get("execute", 0)
    )
    follow_up = tuple(
        o.ref
        for o in questions
        if not work.has_plan or o.stage == "explore" or (exploration and exploration.ref == o.ref)
    )
    pending = tuple(dict.fromkeys((*actionable, *work.pending_actions, *follow_up)))
    first_design = not work.design_ready and uncovered and "design" not in state.latest and not verified
    return Progress(
        criteria=None if work.criteria_ready or work.inapplicable else (),
        design=design,
        questions=bool(questions),
        pending=() if unbound or first_design else pending,
        observed=bool(verified) and not unbound,
        gaps=actionable,
        passed=tuple(k for k in work.required if k in verified) if work.has_plan else (),
        explored=explored,
        skip_blocked=bool(pending or work.design_gaps or work.blocked),
    )
