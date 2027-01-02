"""One verified next action at a time. Domain policy owns assessment and publication."""

import asyncio
from collections.abc import Callable
from hashlib import sha256
from typing import Protocol

from qa_runtime.adapters.decision_log import DecisionLog
from qa_runtime.decisions import (
    Assessment,
    Checkpoint,
    Choice,
    Limits,
    Observation,
    ReadHalt,
    Reading,
    Reply,
    Step,
    check_choice,
    stalled,
)
from qa_runtime.errors import RuntimeFailure
from qa_runtime.work import Budget, Result, Submission, blocked


class Host(Protocol):
    def assess(self, observations: tuple[Observation, ...], now: int) -> tuple[Assessment, ...]: ...
    def packet(self, state: Checkpoint, checks: tuple[Assessment, ...], now: int) -> str | None: ...
    async def choose(self, packet: str, turn: int) -> Reply: ...
    async def read(self, choice: Choice) -> Reading | ReadHalt: ...
    def publish(
        self, state: Checkpoint, checks: tuple[Assessment, ...], reason: str, now: int
    ) -> tuple[bytes, tuple[Result, ...]]: ...


def _stop(state, checks, limits):
    if state.steps:
        last = state.steps[-1]
        if last.stop:
            return last.stop
        if last.refusal and state.refused > limits.repairs:
            return "REPAIR_LIMIT"
        if last.observation and stalled(state.observations, checks, limits.max_stalls):
            return "NO_PROGRESS"
    if any(c.state in {"open", "confirm"} and not c.actions for c in checks):
        return "UNRESOLVED_OBSERVATION"
    if state.selected:
        if check_choice(state.selected, checks, state.observations):
            return "STALE_DECISION"
        if state.selected.action == "finish":
            return "FINISHED"
        if not state.available.reads:
            return "READ_LIMIT"
    elif not state.available.calls or not state.available.tokens:
        return "MODEL_LIMIT"
    return None


async def _read(host: Host, choice: Choice, history, reserve: Budget, clock) -> Step:
    reading = await host.read(choice)
    at = int(clock())
    if isinstance(reading, ReadHalt):
        used = reserve if reading.sent else Budget(calls=0, tokens=0, reads=0)
        return Step(at=at, used=used, stop=reading.reason)
    else:
        if any((r.session, r.attempt) == (reading.session, reading.attempt) for r in history):
            raise blocked("DUPLICATE_RECEIPT")
        observation = Observation(**reading.model_dump(), action=choice.action, ref=f"R{len(history) + 1}", at=at)
        return Step(at=at, used=reserve, observation=observation)


async def _choose(host: Host, packet: str, turn: int, history, reserve: Budget, clock) -> Step:
    reply = await host.choose(packet, turn)
    at = int(clock())
    current = host.assess(history, at)
    refusal = check_choice(reply.choice, current, history)
    confirmation = not refusal and any(c.fact == reply.choice.fact and c.state == "confirm" for c in current)
    if refusal:
        # Journal the trusted explanation, never arbitrary IDs from a rejected reply.
        reply = reply.model_copy(update={"choice": None})
    return Step(
        at=at,
        used=Budget(calls=1, tokens=min(reserve.tokens, reply.tokens), reads=0),
        reply=reply,
        refusal=refusal,
        confirmation=confirmation,
        stop="MODEL_LIMIT" if reply.tokens > reserve.tokens else None,
    )


async def drive(
    log: DecisionLog,
    entry: Submission,
    limits: Limits,
    host: Host,
    *,
    enabled: Callable[[], bool],
    steps: int | None = None,
) -> Checkpoint:
    """A step boundary is one settled provider call or one settled read."""
    if steps is not None and (type(steps) is not int or steps <= 0):
        raise blocked("INVALID_STEP_LIMIT")
    key = entry.key
    state = await log.start(entry, limits.budget)
    while not state.finished and not state.pending:
        now = int(log.clock())
        if state.steps and state.steps[-1].at > now:
            raise blocked("CLOCK_MOVED")
        history = state.observations
        checks = host.assess(history, now)
        choice = state.selected
        reason = _stop(state, checks, limits)
        if not reason and steps == 0:
            break
        if not reason and not enabled():
            reason = "ACCESS_REVOKED"
        if not reason and choice is None:
            packet = host.packet(state, checks, now)
            if packet is None:
                reason = "CONTEXT_LIMIT"
        if reason:
            report, results = host.publish(state, checks, reason, now)
            return await log.publish(key, state, report, results, reason)
        if choice is not None:
            item = choice.fact
            basis = choice.model_dump_json()
            reserve = Budget(calls=0, tokens=0, reads=1)
        else:
            item = next((c.fact for c in checks if c.actions), checks[0].fact)
            basis = packet
            reserve = Budget(calls=1, tokens=state.available.tokens, reads=0)
        fence = await log.reserve(
            key, state, item=item, budget=reserve, seconds=limits.timeout, basis=sha256(basis.encode()).hexdigest()
        )
        if not enabled():
            step = Step(at=int(log.clock()), used=Budget(calls=0, tokens=0, reads=0), stop="ACCESS_REVOKED")
        else:
            try:
                async with asyncio.timeout(limits.timeout):
                    if choice is not None:
                        step = await _read(host, choice, history, reserve, log.clock)
                    else:
                        turn = limits.budget.calls - state.available.calls + 1
                        step = await _choose(host, packet, turn, history, reserve, log.clock)
            except RuntimeFailure:
                raise
            except Exception:
                # The sent marker holds the reservation until the host reconciles the external journal.
                raise blocked("OUTCOME_UNKNOWN") from None
        state = await log.append(key, state, fence, step)
        if steps is not None:
            steps -= 1
    return state
