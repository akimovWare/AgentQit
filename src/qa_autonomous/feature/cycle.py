"""Resume a bounded, read-only feature cycle from one authoritative workflow."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Protocol
from uuid import uuid4

from qa_autonomous.core.state import after
from qa_autonomous.feature.agent import FeatureAgent, Prepared
from qa_autonomous.feature.audit_inputs import collect, from_feature
from qa_autonomous.feature.catalog import Inventory
from qa_autonomous.feature.cycle_state import Action, Cycle, Profile, Request, Sample, Ticket
from qa_autonomous.feature.design import TableDesigner
from qa_autonomous.feature.fixtures import Lease
from qa_autonomous.feature.runner import Executor
from qa_autonomous.feature.workflow import Auditor, Workflow
from qa_autonomous.sdk.messages import Stamp, digest, rejected, utc_now


class Journal(Protocol):
    clock: Callable[[], Stamp]

    async def start(self, run: Cycle) -> Cycle: ...
    async def save(self, previous: Cycle, *, until: Stamp | None = None, **changes) -> Cycle: ...


type Reader = Callable[[Ticket], Awaitable[Sample]]


def _seconds(now: Stamp, until: Stamp) -> float:
    return (datetime.fromisoformat(until) - datetime.fromisoformat(now)).total_seconds()


class _Observer:
    """Adapt an approved table to Executor. No preparation transitions or write port."""

    def __init__(self, profile: Profile, reader: Reader, clock: Callable[[], Stamp]):
        self.profile = profile
        self.reader = reader
        self.clock = clock
        self.agent = FeatureAgent(self.snapshot, TableDesigner(), self.inventory, self.execution)

    async def snapshot(self, key):
        return self.profile.feature

    async def inventory(self, design):
        return Inventory(tuple(c.binding for c in self.profile.checks), (), ())

    @asynccontextmanager
    async def execution(self, task):
        yield Executor(self, task.inventory, "local")

    async def ready(self, feature):
        return self.profile.build

    async def acquire(self, run, case, target):
        self.state = target
        return Lease(
            run=run, case=case, subject=self.profile.subject, generation=self.run.version, expires=after(utc_now(), 30)
        )

    async def current(self, lease):
        return self.state

    async def release(self, lease, *, quarantine):
        self.state = None

    def oracle(self, objective, vector):
        return self.profile.check(objective.capability).expected

    async def read(self, lease, objective, vector):
        now = self.clock()
        action = self.run.pending
        if self.calls >= action.reads:
            raise rejected("READ_LIMIT")
        if not self.run.at <= now < action.until:
            raise rejected("STALE_RESPONSE")
        ticket = Ticket(
            run_id=lease.run,
            action=action.action,
            attempt=uuid4().hex,
            check=lease.case,
            scope=self.run.flow.audit.scope(lease.case),
            subject=lease.subject,
            vector=vector.key,
            build=self.profile.build,
            binding=self.profile.check(objective.capability).binding,
            issued_at=now,
            until=action.until,
        )
        self.calls += 1
        sample = await self.reader(ticket)
        if not isinstance(sample, Sample) or sample.ticket != ticket:
            self.mismatched = True
            raise rejected("STALE_RESPONSE")
        if not ticket.issued_at <= sample.observed_at <= self.clock() < sample.valid_until:
            raise rejected("INVALID_WINDOW")
        self.receipts[digest(sample)] = sample
        return sample.reading()

    def verify(self, scope, reading):
        sample = self.receipts.get(reading.evidence)
        if sample and sample.ticket.scope == scope and reading == sample.reading():
            return sample.observed_at, sample.valid_until
        return None

    async def observe(self, run: Cycle, task: Prepared, store: Journal) -> Cycle:
        self.run = run
        self.calls = 0
        self.mismatched = False
        self.receipts = {}
        action = run.pending
        try:
            async with asyncio.timeout(_seconds(self.clock(), action.until)) as limit:
                assessment = await self.agent.execute(
                    run.run_id, task, observe=(action.check,), pins=dict(run.flow.audit.pins)
                )
        except TimeoutError:
            raise rejected("STALE_RESPONSE") from None
        now = self.clock()
        if limit.expired() or self.mismatched or now >= action.until:
            raise rejected("STALE_RESPONSE")
        question = "Does a fresh observation reproduce the discrepancy?" if action.step.stage == "explore" else None
        audit = collect(
            run.flow.audit, task, assessment.result, oracle=self.oracle, verify=self.verify, now=now, question=question
        )
        row = assessment.result.outcomes[0]
        done = action.model_copy(update={"reads": self.calls, "outcome": row.reason})
        return await store.save(
            run,
            at=now,
            until=action.until,
            status="READY",
            reason="OBSERVED",
            flow=run.flow.update(audit, now),
            samples=(*run.samples, *self.receipts.values()),
            actions=(*run.actions[:-1], done),
        )


async def _review(store: Journal, run: Cycle, auditor: Auditor) -> Cycle:
    run.verify()
    action = run.pending
    snapshot = None

    async def record(screen):
        nonlocal snapshot
        snapshot = digest(screen)
        return await auditor(screen)

    flow = await run.flow.review(record, clock=store.clock, timeout=_seconds(store.clock(), action.until))
    now = store.clock()
    outcome = "REVIEW_REJECTED" if flow == run.flow else "APPROVED" if flow.approved else "CHALLENGED"
    done = action.model_copy(update={"outcome": outcome, "snapshot": snapshot})
    return await store.save(
        run,
        at=now,
        until=action.until,
        flow=flow,
        status="BLOCKED" if flow == run.flow else "READY",
        reason=outcome,
        actions=(*run.actions[:-1], done),
    )


async def _step(store: Journal, run: Cycle, observer: _Observer, task: Prepared, auditor: Auditor) -> Cycle:
    now = store.clock()
    flow = run.flow
    step = flow.next(now)
    screen = flow.report(now)
    check = None

    async def stop(reason: str, status: str = "BLOCKED") -> Cycle:
        return await store.save(run, at=now, status=status, reason=reason)

    if now >= run.deadline:
        return await stop("DEADLINE")
    if any(r.reason == "STALE_EVIDENCE" for r in screen.checks):
        return await stop("STALE_EVIDENCE")
    if step.stage == "execute":
        check = step.targets[0]
        if any(check in c.affected and now <= c.at for c in flow.audit.challenges):
            if run.reason == "FRESH_READ_REQUIRED":
                return run
            return await stop("FRESH_READ_REQUIRED", "WAITING")
    elif screen.gaps or screen.next.stage not in {"report", "explore"}:
        return await stop("INCOMPLETE_COVERAGE")
    elif step.stage == "explore":
        check = next((r.target.check for r in screen.checks if r.verdict == "FAIL"), None)
        if not check:
            audit = flow.audit.skip_exploration("All approved prepared states were checked.", now)
            return await store.save(
                run, at=now, until=run.deadline, flow=flow.update(audit, now), reason="EXPLORATION_SKIPPED"
            )
    elif step.stage == "report" and flow.approved and not screen.stop:
        until = min(run.deadline, *(r.evidence.valid_until for r in screen.checks if r.evidence))
        return await store.save(run, at=now, until=until, status="COMPLETED", reason="REVIEWED")
    elif step.stage != "audit":
        return await stop("INCOMPLETE_COVERAGE")

    # Reserve before I/O. A crashed owner cannot refund its reservation.
    reads = min(2, run.request.max_reads - run.reads) if check else 0
    if check and not reads:
        return await stop("READ_LIMIT")
    if not check and run.reviews >= run.request.max_reviews:
        return await stop("REVIEW_LIMIT")
    action = Action(
        action=uuid4().hex,
        position=run.version + 1,
        step=step,
        check=check,
        reads=reads,
        until=min(run.deadline, after(now, 30)),
    )
    claimed = await store.save(
        run, at=now, until=action.until, status="RUNNING", reason="CLAIMED", actions=(*run.actions, action)
    )
    if check:
        return await observer.observe(claimed, task, store)
    return await _review(store, claimed, auditor)


async def drive(
    store: Journal,
    request: Request,
    profile: Profile,
    reader: Reader,
    auditor: Auditor,
    *,
    steps: int | None = None,
    ready: bool = True,
    cancel: bool = False,
) -> Cycle:
    """Start or resume by project/request ID. Operational controls are not task inputs."""
    if (request.project, request.goal) != (profile.project, profile.feature.key):
        raise rejected("UNSUPPORTED_GOAL", "The project or goal is not in the approved prepared profile.")
    if steps is not None and steps < 1:
        raise rejected("INVALID_STEP_LIMIT")
    observer = _Observer(profile, reader, store.clock)
    task = await observer.agent.inspect(request.goal)
    run_id = f"cycle_{uuid4().hex}"
    audit = from_feature(
        task,
        run=run_id,
        build=profile.build,
        pins={s.ref: s.revision for s in profile.feature.sources},
        subjects={c.name: profile.subject for c in task.design.proposal.cases},
    )
    now = store.clock()
    run = await store.start(
        Cycle(
            run_id=run_id,
            request=request,
            profile=profile,
            stamp=task.stamp,
            created_at=now,
            at=now,
            deadline=after(now, request.seconds),
            # Workflow.budget gates optional proposals. This host follows next() directly.
            flow=Workflow(audit=audit, budget=1, independent=True),
        )
    )
    while not run.terminal:
        now = store.clock()
        if now < run.at:
            raise rejected("CLOCK_MOVED")
        if cancel or now >= run.deadline:
            reason = "USER_CANCELLED" if cancel else "DEADLINE"
            actions = run.actions
            if run.pending:
                actions = (*actions[:-1], run.pending.model_copy(update={"outcome": reason}))
            return await store.save(
                run, at=now, status="CANCELLED" if cancel else "BLOCKED", reason=reason, actions=actions
            )
        if run.pending:
            if now < run.pending.until:
                return run
            abandoned = run.pending.model_copy(update={"outcome": "EXPIRED"})
            run = await store.save(
                run, at=now, status="READY", reason="EXPIRED", actions=(*run.actions[:-1], abandoned)
            )
        if not ready:
            if run.status == "WAITING":
                return run
            return await store.save(run, at=now, status="WAITING", reason="INPUT_REQUIRED")
        if steps == 0:
            break
        run = await _step(store, run, observer, task, auditor)
        if run.status == "WAITING":
            break
        if steps is not None:
            steps -= 1
    return run
