"""One durable read-only decision loop for the CLI and service workers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import uuid4

from pydantic import ValidationError

from qa_autonomous.core.plan import Check, Grant, Plan
from qa_autonomous.core.state import TERMINAL, Assessment, Observation, Run, Scope, after
from qa_autonomous.sdk.messages import Action, Fact, Reply, Step, Stop, digest, rejected, utc_now
from qa_autonomous.sdk.ports import ModelProvider
from qa_runtime.errors import RuntimeFailure
from qa_runtime.security import SecretRedactor


class Repository(Protocol):
    async def create(self, run: Run) -> Run: ...
    async def load(self, run_id: str, owner: str) -> Run: ...
    async def save(self, run: Run, event: str, now: str) -> Run: ...


class Host(Protocol):
    """Trusted composition. Model code has no access to this interface."""

    async def grant(self, run: Run) -> Grant: ...
    async def ready(self, run: Run) -> bool: ...
    async def prepare(self, action: Action, scope: Scope) -> None: ...
    async def observe(self, action: Action, scope: Scope) -> Observation: ...
    def evaluate(self, check: Check, observation: Observation, run: Run) -> Assessment: ...
    async def aclose(self) -> None: ...


def new_run(
    *,
    plan: Plan,
    owner: str,
    request_id: str,
    profile: str,
    provider: str,
    provider_hash: str,
    now: str,
    ttl: int = 3600,
    generation: int = 1,
    previous_run: str | None = None,
) -> Run:
    if type(ttl) is not int or ttl < 1 or ttl > 86400:
        raise rejected("INVALID_WINDOW")
    return Run(
        run_id="qa-" + uuid4().hex,
        owner=owner,
        request_id=request_id,
        profile=profile,
        provider=provider,
        provider_hash=provider_hash,
        plan=plan,
        generation=generation,
        previous_run=previous_run,
        created_at=now,
        deadline_at=after(now, ttl),
        request_hash=digest([plan.ref, owner, profile, provider, provider_hash, ttl, generation, previous_run]),
    )


async def publish(store: Repository, run: Run, now: str) -> Run:
    if run.status == "FINALIZING" and run.snapshot:
        run.status = run.snapshot["status"]
        return await store.save(run, "published", now)
    return run


async def cancel(store: Repository, run: Run, now: str) -> Run:
    if run.status not in TERMINAL and run.status != "FINALIZING":
        run.finish(now, "OPERATOR_CANCELLED", cancel=True)
        run = await store.save(run, "cancelled", now)
    return await publish(store, run, now)


@dataclass
class Runner:
    store: Repository
    host: Host
    model: ModelProvider
    provider_hash: str
    clock: Callable[[], str] = utc_now
    redactor: SecretRedactor | None = None

    def _timeout(self, run: Run, limit: float) -> float:
        remaining = (datetime.fromisoformat(run.deadline_at) - datetime.fromisoformat(self.clock())).total_seconds()
        if remaining <= 0:
            raise rejected("DEADLINE")
        return min(limit, remaining)

    def _step(self, run: Run, check: Check, scope: Scope, ceiling: int | None) -> Step:
        facts = [Fact(ref=check.requirement, kind="requirement", summary=check.expectation[:300])]
        # The model sees a bounded window. The authoritative journal keeps every observation.
        relevant = list(dict.fromkeys((*check.prerequisites, *reversed(run.records))))
        for key in relevant[:63]:
            record = run.records[key]
            facts.append(Fact(ref=record.ref, kind="observation", summary=f"{key} / {record.assessment.actual}"[:300]))
        return Step(
            schema="qa.step/v1",
            provider=run.provider,
            run_id=run.run_id,
            attempt_id=scope.attempt_id,
            call_id=scope.call_id,
            plan_ref=run.plan.ref,
            plan_version=run.plan.version,
            deadline_at=run.deadline_at,
            goal=run.plan.goal,
            checks=(check.check_id,),
            facts=tuple(facts),
            operations=(check.operation,),
            input_refs=(check.subject,),
            token_ceiling=ceiling,
        )

    async def _authorize(self, run: Run, check: Check) -> bool:
        if self.provider_hash != run.provider_hash:
            raise rejected("PROVIDER_CHANGED")
        async with asyncio.timeout(self._timeout(run, 20)):
            ready = await self.host.ready(run)
            grant = await self.host.grant(run)
        now = self.clock()
        grant.require(run.owner, run.plan, check, now, run.generation)
        if now >= run.deadline_at:
            raise rejected("DEADLINE")
        if any(run.records[key].observation.valid_until <= now for key in check.prerequisites):
            raise rejected("STALE_PRECONDITION")
        return ready is True

    async def _decide(self, run: Run, check: Check) -> tuple[Run, Action]:
        plan = run.plan
        ceiling = None if plan.max_tokens is None else plan.max_tokens - run.tokens - run.reserved
        if (
            (ceiling is not None and ceiling < 1)
            or (plan.max_calls is not None and run.calls >= plan.max_calls)
            or (plan.max_reads is not None and run.reads >= plan.max_reads)
        ):
            raise rejected("BUDGET_EXHAUSTED")
        now = self.clock()
        scope = Scope(
            run_id=run.run_id,
            attempt_id="try-" + uuid4().hex,
            call_id="call-" + uuid4().hex,
            plan_ref=plan.ref,
            check_id=check.check_id,
            subject=check.subject,
            operation=check.operation,
            build=plan.build,
            catalog=plan.catalog,
            started_at=now,
        )
        step = self._step(run, check, scope, ceiling)
        if (self.redactor or SecretRedactor()).redact(step.model_dump()) != step.model_dump():
            raise rejected("SENSITIVE_INPUT")
        run.status = "RUNNING"
        run.reason = run.next_check_at = None
        run.calls += 1
        run.reserved += ceiling or 0
        run.pending = scope
        run.pending_phase = "model"
        run.lease_until = after(now, 90)
        run = await self.store.save(run, "model_reserved", now)
        async with asyncio.timeout(self._timeout(run, 40)):
            candidate = await self.model.decide(step)
        reply = Reply.model_validate_json(candidate.model_dump_json(by_alias=True))
        reply.verify(step, self.clock())
        if reply.usage.total is not None:
            run.reserved -= ceiling or 0
            run.tokens += reply.usage.total
        else:
            run.unknown_usage = True
        proposal = reply.decision.proposal
        run.clear_pending()
        if isinstance(proposal, Stop):
            run.gaps[check.check_id] = "MODEL_STOPPED"
            await self.store.save(run, "model_stopped", self.clock())
            raise rejected("MODEL_STOPPED")
        if not isinstance(proposal, Action) or proposal.input_refs != (check.subject,):
            await self.store.save(run, "decision_rejected", self.clock())
            raise rejected("UNEXPECTED_DECISION")
        async with asyncio.timeout(self._timeout(run, 10)):
            await self.host.prepare(proposal, scope)
        if not await self._authorize(run, check):
            await self.store.save(run, "admission_lost", self.clock())
            raise rejected("BUILD_CHANGED")
        run.pending = scope.model_copy(update={"started_at": self.clock()})
        run.pending_phase = "read"
        run.lease_until = after(self.clock(), 90)
        run.reads += 1
        run = await self.store.save(run, "read_reserved", self.clock())
        return run, proposal

    async def _observe(self, run: Run, check: Check, action: Action) -> Run:
        assert run.pending is not None
        async with asyncio.timeout(self._timeout(run, 55)):
            fact = await self.host.observe(action, run.pending)
        now = self.clock()
        fact.validate_for(run.pending, now)
        if (self.redactor or SecretRedactor()).redact(fact.data) != fact.data:
            raise rejected("SENSITIVE_EVIDENCE")
        if not await self._authorize(run, check):
            raise rejected("BUILD_CHANGED")
        assessment = self.host.evaluate(check, fact, run)
        run.accept(check, fact, assessment, self.clock())
        run.clear_pending()
        return await self.store.save(run, "observation_recorded", self.clock())

    async def _finish(self, run: Run, reason: str | None = None) -> Run:
        now = self.clock()
        run.finish(now, reason)
        return await publish(self.store, await self.store.save(run, "snapshot", now), now)

    async def drive(self, run: Run, *, steps: int | None = None) -> Run:
        """Consume at most steps completed observations. Waiting never holds a model call."""
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(aclosing(self.host))
            await stack.enter_async_context(aclosing(self.model))
            if run.status in TERMINAL or run.status == "FINALIZING":
                return await publish(self.store, run, self.clock())
            if run.pending:
                if self.clock() < min(run.lease_until or run.deadline_at, run.deadline_at):
                    raise rejected("ACTIVE_WRITER")
                return await self._finish(run, "INTERRUPTED_CALL")
            count = 0
            while steps is None or count < steps:
                if self.clock() >= run.deadline_at:
                    return await self._finish(run, "DEADLINE")
                check = run.choose()
                if check is None:
                    return await self._finish(run)
                try:
                    if not await self._authorize(run, check):
                        run.status = "WAITING"
                        run.waits += 1
                        run.reason = "BUILD_PENDING"
                        delay = (30, 60, 120, 300)[min(run.waits - 1, 3)]
                        run.next_check_at = min(run.deadline_at, after(self.clock(), delay))
                        run = await self.store.save(run, "waiting", self.clock())
                        if not await self._authorize(run, check):
                            return run
                    run, action = await self._decide(run, check)
                    run = await self._observe(run, check, action)
                except (RuntimeFailure, ValidationError, OSError, TimeoutError, ValueError) as error:
                    if isinstance(error, RuntimeFailure) and error.code == "STALE_WRITER":
                        raise
                    current = await self.store.load(run.run_id, run.owner)
                    if current.status in TERMINAL or current.status == "FINALIZING":
                        return await publish(self.store, current, self.clock())
                    if current.pending and (not run.pending or current.pending.call_id != run.pending.call_id):
                        raise rejected("STALE_WRITER") from None
                    code = error.code if isinstance(error, RuntimeFailure) else "PROVIDER_FAILURE"
                    return await self._finish(current, code)
                count += 1
            return run
