"""Recover journal facts without choosing work or issuing stage events."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Self, get_args

from qa_autonomous.sdk.messages import rejected
from qa_autonomous.sdk.stage_contracts import Observation, Stage, StageEvent, Work

_STAGES = get_args(Stage.__value__)


def reread(stage: Stage, check: str | None, ref: str | None) -> str | None:
    """Only a named, justified execution return withdraws a previous verification."""
    return check if stage == "execute" and ref else None


@dataclass(frozen=True)
class Projection:
    """Read-only facts at a journal position. Only the current revision earns credit."""

    revision: str
    budget: int
    work: Work
    position: int
    active: Stage | None
    observations: Mapping[str, Observation]
    verified: Mapping[str, int]
    rechecks: frozenset[str]
    latest: Mapping[Stage, StageEvent]
    resumed: Mapping[Stage, int]
    facts_only: frozenset[Stage]

    @property
    def statuses(self) -> dict[Stage, str]:
        return {stage: self._status(stage) for stage in _STAGES}

    def _status(self, stage: Stage) -> str:
        if event := self.latest.get(stage):
            return event.status
        return "active" if self.active == stage else "pending"

    def _after(self, events: tuple[StageEvent, ...]) -> Self:
        """Apply this turn's contiguous decisions without copying or replaying observations."""
        if not events:
            return self
        return self._restore(events, revision=self.revision, budget=self.budget, work=self.work, previous=self)

    @classmethod
    def _restore(
        cls,
        events: Iterable[Observation | StageEvent],
        *,
        revision: str,
        budget: int,
        work: Work,
        previous: Self | None = None,
    ) -> Self:
        observations: dict[str, Observation] = {}
        known = previous.observations if previous else MappingProxyType(observations)
        latest = dict(previous.latest) if previous else {}
        resumed = dict(previous.resumed) if previous else {}
        verified = dict(previous.verified) if previous else {}
        rechecks = set(previous.rechecks) if previous else set()
        facts_only = set(previous.facts_only) if previous else set()
        active = previous.active if previous else work.active
        position = previous.position if previous else 0
        blocked = set(work.blocked)

        for event in _validated(events, work.turn, previous):
            position = event.order
            if event.revision != revision:
                continue
            if isinstance(event, Observation):
                observations[event.ref] = event
                if event.eligible and event.role == "verification":
                    for key in event.verifies or (event.check,):
                        if key not in blocked:
                            verified[key] = position
                            rechecks.discard(key)
                continue
            if event.status == "facts_only":
                facts_only.add(event.stage)
                continue
            event.verify_reference(known, latest.get(event.stage))
            latest[event.stage] = event
            if event.status == "reopened" and (check := reread(event.stage, event.check, event.ref)):
                verified.pop(check, None)
                rechecks.add(check)
            if event.status in {"resumed", "reopened"}:
                resumed[event.stage] = position
            if event.status in {"active", "reopened", "resumed"}:
                active = event.stage
            elif active == event.stage:
                active = None

        return cls(
            revision,
            budget,
            work,
            position,
            active,
            known,
            MappingProxyType(verified),
            frozenset(rechecks),
            MappingProxyType(latest),
            MappingProxyType(resumed),
            frozenset(facts_only),
        )


def _validated(
    events: Iterable[Observation | StageEvent], turn: int, previous: Projection | None
) -> Iterator[Observation | StageEvent]:
    """Check order, turns and reference uniqueness across all revisions before filtering."""
    position = previous.position if previous else 0
    last_turn = previous.work.turn if previous else 0
    seen: set[str] = set()
    for event in events:
        if (
            not isinstance(event, (Observation, StageEvent))
            or event.order <= position
            or not last_turn <= event.turn <= turn
            or not event.revision
        ):
            raise rejected("INVALID_STAGE_HISTORY", "Supply a complete ordered journal through the current turn.")
        if previous and (
            event.order != position + 1 or event.revision != previous.revision or not isinstance(event, StageEvent)
        ):
            raise rejected("STALE_DECISION")
        if isinstance(event, Observation):
            if event.ref in seen:
                raise rejected("DUPLICATE_EVIDENCE")
            seen.add(event.ref)
        position, last_turn = event.order, event.turn
        yield event
