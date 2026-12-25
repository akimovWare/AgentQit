"""Plan bounded state transitions. Only the trusted host has credentials or subject identities."""

from __future__ import annotations

from collections import deque
from contextlib import suppress
from typing import Annotated, Literal, Protocol, Self

from pydantic import Field, model_validator

from qa_autonomous.sdk.design import Fingerprint, Value, Values
from qa_autonomous.sdk.messages import Id, Message, Operation, Positive, Stamp, digest, rejected, utc_now


class State(Message):
    facts: Values

    @model_validator(mode="after")
    def valid(self) -> Self:
        if len(set(f.name for f in self.facts)) != len(self.facts) or any(f.value < 0 for f in self.facts):
            raise ValueError("Invalid fixture state")
        return self

    @classmethod
    def of(cls, facts: dict[str, int]) -> State:
        return cls(facts=tuple(Value(name=k, value=v) for k, v in sorted(facts.items())))

    def as_dict(self) -> dict[str, int]:
        return {f.name: f.value for f in self.facts}

    def matches(self, target: State) -> bool:
        return target.as_dict().items() <= self.as_dict().items()


class Transition(Message):
    """One unit of a reviewed capability, e.g. consuming two credits to obtain one pass."""

    capability: Id
    delta: Annotated[Values, Field(min_length=1)]
    max_units: Annotated[int, Field(ge=1, le=10**9)]

    @model_validator(mode="after")
    def valid(self) -> Self:
        if len(set(d.name for d in self.delta)) != len(self.delta) or any(d.value == 0 for d in self.delta):
            raise ValueError("Use distinct nonzero changes")
        return self

    def apply(self, state: State, units: int) -> State | None:
        facts = state.as_dict()
        if not 1 <= units <= self.max_units:
            return None
        for d in self.delta:
            if d.name not in facts:
                return None
            value = facts[d.name] + units * d.value
            if not 0 <= value <= 10**12:
                return None
            facts[d.name] = value
        return State.of(facts)


class Move(Message):
    capability: Id
    units: Positive
    before: State
    after: State


def route(
    start: State, target: State, transitions: tuple[Transition, ...], *, max_steps: int | None = None
) -> tuple[Move, ...] | None:
    """Search reachable states without a default action count. Retain the memory guard."""
    if (
        len(transitions) > 16
        or len({t.capability for t in transitions}) != len(transitions)
        or (max_steps is not None and (type(max_steps) is not int or max_steps < 0))
    ):
        raise rejected("INVALID_TRANSITIONS")
    if not target.as_dict().keys() <= start.as_dict().keys():
        return None
    goal = target.as_dict()
    queue = deque([(start, ())])
    seen = {frozenset(start.as_dict().items())}
    while queue:
        current, moves = queue.popleft()
        if current.matches(target):
            return moves
        if len(moves) == max_steps:
            continue
        for transition in transitions:
            facts = current.as_dict()
            amounts = set(range(1, min(transition.max_units, 16) + 1))
            for d in transition.delta:
                if d.name in facts and d.name in goal:
                    amounts.add((goal[d.name] - facts[d.name]) // d.value)
                # Include large prerequisites in integer minor units, e.g. top up before a purchase.
                if d.name in facts and d.value > 0:
                    for follow in transitions:
                        deltas = {v.name: v.value for v in follow.delta}
                        if deltas.get(d.name, 0) >= 0:
                            continue
                        for name, gain in deltas.items():
                            if gain > 0 and name in goal and name in facts:
                                count = (goal[name] - facts[name]) // gain
                                required = goal.get(d.name, 0) - count * deltas[d.name]
                                amounts.add((required - facts[d.name]) // d.value)
            for units in sorted(amounts, reverse=True):
                result = transition.apply(current, units)
                if result is None:
                    continue
                key = frozenset(result.as_dict().items())
                if key in seen:
                    continue
                move = Move(capability=transition.capability, units=units, before=current, after=result)
                forward = (*moves, move)
                if result.matches(target):
                    return forward
                if len(seen) >= 2048:
                    return None
                queue.append((result, forward))
                seen.add(key)
    return None


class Lease(Message):
    run: Id
    case: Id
    subject: Id
    generation: Positive
    expires: Stamp


class Intent(Message):
    lease: Lease
    plan: Fingerprint
    operation: Operation
    definition: Fingerprint
    move: Move
    sequence: Positive

    @property
    def key(self) -> str:
        return digest(self)


class Permit(Message):
    actor: Id
    intent: Fingerprint
    parameters: Fingerprint
    environment: Literal["qa"]
    expires: Stamp
    active: bool
    host_permitted: bool
    allow_mutation: bool

    def require(self, actor: str, intent: Intent, now: str) -> None:
        if (
            self.environment != "qa"
            or actor != self.actor
            or self.intent != intent.key
            or now >= min(self.expires, intent.lease.expires)
            or not self.active
            or not self.allow_mutation
            or not self.host_permitted
        ):
            raise rejected("WRITE_DENIED")


class Receipt(Message):
    intent: Fingerprint
    parameters: Fingerprint
    reference: Id
    observed: State
    confirmed: bool
    evidence: Fingerprint


class FixtureHost(Protocol):
    """An existing pending intent must fence new dispatches across crashes and workers."""

    async def current(self, lease: Lease) -> State: ...
    async def authorize(self, intent: Intent) -> Permit: ...
    async def reserve(self, intent: Intent, permit: Permit) -> bool: ...
    async def dispatch(self, intent: Intent, permit: Permit) -> None: ...
    async def reconcile(self, intent: Intent, permit: Permit) -> Receipt: ...
    async def settle(self, intent: Intent, receipt: Receipt) -> None: ...


async def prepare(host: FixtureHost, actor: str, intent: Intent) -> Receipt:
    """Reserve durably before I/O. False from reserve means reconcile only, even after restart."""
    permit = await host.authorize(intent)
    permit.require(actor, intent, utc_now())
    if await host.reserve(intent, permit):
        permit.require(actor, intent, utc_now())
        # A transport exception may follow a commit. Cancellation preserves the reservation.
        with suppress(Exception):
            await host.dispatch(intent, permit)
    receipt = await host.reconcile(intent, permit)
    if (
        not receipt.confirmed
        or receipt.intent != intent.key
        or receipt.parameters != permit.parameters
        or receipt.observed.as_dict() != intent.move.after.as_dict()
        or (await host.current(intent.lease)).as_dict() != receipt.observed.as_dict()
    ):
        raise rejected("WRITE_UNRESOLVED")
    await host.settle(intent, receipt)
    return receipt
