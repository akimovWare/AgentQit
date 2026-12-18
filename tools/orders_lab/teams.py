"""Compare four allocation policies on isolated copies of one seeded Orders batch."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import time
from dataclasses import asdict, dataclass
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .cases import TASKS
from .models import Endpoint, Scripted
from .scheduler import GuardedClient, Leases, Meter, Stopped, TeamTrace
from .trials import Outcome, ratio, run_trial, total

ARMS = ("single", "independent", "static", "coordinated")
REGIMES = ("budget", "deadline")


@dataclass(frozen=True)
class Settings:
    seed: int = 17
    calls: int = 160
    tools: int = 95
    tokens: int = 100000
    per_request: int = 1024
    seconds: int = 120
    lease: int = 60
    parallel: int = 3
    target: float = 1.0

    def __post_init__(self):
        if not 0 < self.target <= 1 or any(v <= 0 for k, v in asdict(self).items() if k != "seed"):
            raise ValueError("Use positive limits and a recall target in (0, 1]")


class Allocation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    queues: list[list[int]]
    tokens: int | None = Field(default=None, ge=0)
    cost: float | None = Field(default=None, ge=0)


async def assign(arm, tasks, coordinator, trace):
    indices = list(range(len(tasks)))
    if arm == "single":
        return [indices]
    if arm == "independent":
        return [indices.copy() for _ in range(3)]
    if arm == "static":
        return [indices[i::3] for i in range(3)]
    # The coordinator can schedule public requirements only. Retry one
    # invalid proposal before giving up, charging both requests.
    for attempt in range(2):
        async with trace.decision("allocate") as event:
            event.retries = attempt
            if isinstance(coordinator, Scripted):
                event.tokens = event.cost = 0
                queues = [[], [], []]
                weights = [0, 0, 0]
                for i, task in enumerate(tasks):
                    worker = weights.index(min(weights))
                    queues[worker].append(i)
                    weights[worker] += 3 if task == "ui" else 1
                return queues
            try:
                reply = Allocation.model_validate(
                    await coordinator.request(
                        {
                            "role": "coordinator",
                            "workers": 3,
                            "tasks": [TASKS[t] for t in tasks],
                            "seed": trace.seed,
                            "prompt": trace.prompt,
                            "token_limit": event.token_limit,
                            "attempt": attempt,
                        }
                    )
                )
            except ValueError:
                event.status = "invalid"
                continue
            event.tokens, event.cost = reply.tokens, reply.cost
            if len(reply.queues) == 3 and sorted(i for queue in reply.queues for i in queue) == indices:
                return reply.queues
            event.status = "invalid"
    raise ValueError("Invalid allocation")


@dataclass
class Attempt:
    index: int
    queue_seconds: float
    outcome: Outcome


DEFAULTS = Settings()
CONTROL = Scripted()


class Batch:
    def __init__(self, arm, regime, settings=DEFAULTS, *, worker=CONTROL, coordinator=CONTROL, tasks=tuple(TASKS)):
        if arm not in ARMS or regime not in REGIMES or not tasks:
            raise ValueError("Unknown comparison or empty batch")
        self.arm, self.regime, self.settings = arm, regime, settings
        self.worker, self.coordinator = worker, coordinator
        self.id = uuid4().hex
        self.started = None
        self.cases = [(task, defect) for task in tasks for defect in (False, True)]
        random.Random(settings.seed).shuffle(self.cases)
        self.attempts: list[Attempt] = []
        self.leases = Leases(settings.parallel)

    def trace(self, task, role, model, seconds):
        return TeamTrace(
            self.id,
            task,
            role,
            model.revision,
            self.settings.seed,
            seconds,
            meter=self.meter,
            remote=isinstance(model, Endpoint),
        )

    async def consume(self, number, queue, queued_at):
        role = "generalist" if self.arm == "single" else f"worker-{number}"
        for index in queue:
            if self.meter.stopped:
                break
            task, defective = self.cases[index]
            trace = outcome = None
            try:
                async with self.leases.hold(index, self.settings.lease):
                    if self.meter.stopped:
                        break
                    seconds = self.settings.lease
                    if self.meter.deadline is not None:
                        seconds = min(seconds, self.meter.deadline - asyncio.get_running_loop().time())
                        if seconds <= 0:
                            self.meter.stopped = "deadline"
                            break
                    delay = time.monotonic() - queued_at
                    trace = self.trace(task, role, self.worker, seconds)
                    outcome = await run_trial(trace, defective, self.worker, client_factory=GuardedClient)
            except TimeoutError:
                # The expired lease is released only after session cleanup.
                pass
            finally:
                if trace:
                    now = time.monotonic()
                    if outcome is None or now - trace.started >= trace.deadline_seconds:
                        outcome = Outcome(trace, defective, trace.verdict, "expired", now)
                    elif trace.recovery or (self.meter.stopped and outcome.result == "infrastructure_error"):
                        outcome = Outcome(trace, defective, outcome.claim, "missing_evidence", now)
                    self.attempts.append(Attempt(index, delay, outcome))

    async def run(self):
        if self.started is not None:
            raise RuntimeError("Each Batch is single-use. Create a new batch for each run.")
        cfg = self.settings
        self.started = time.monotonic()
        deadline = None
        limits = (cfg.calls, cfg.tools, cfg.tokens)
        if self.regime == "deadline":
            deadline = asyncio.get_running_loop().time() + cfg.seconds
            limits = (None, None, None)
        self.meter = Meter(deadline, *limits, cfg.per_request)
        self.planner = self.trace("allocate", "coordinator", self.coordinator, cfg.seconds if deadline else cfg.lease)
        self.planner.prompt = "allocate/v1"
        try:
            async with asyncio.timeout_at(deadline):
                try:
                    async with asyncio.timeout(self.planner.deadline_seconds):
                        queues = await assign(
                            self.arm, [task for task, _ in self.cases], self.coordinator, self.planner
                        )
                except Stopped:
                    queues = []
                except Exception:
                    self.meter.stopped = "coordination_error"
                    queues = []
                queued_at = time.monotonic()
                async with asyncio.TaskGroup() as group:
                    for number, queue in enumerate(queues):
                        group.create_task(self.consume(number, queue, queued_at))
        except TimeoutError:
            self.meter.stopped = "deadline"
        return self.report()

    def report(self):
        coverage, hits, executed = set(), {}, []
        alarms = incomplete = expired = unresolved = recovered = 0
        events = self.planner.events.copy()
        for attempt in self.attempts:
            index, outcome = attempt.index, attempt.outcome
            trace = outcome.trace
            events.extend(trace.events)
            if any(e.name in {"browser_action", "invoke_operation", "observe_operation"} for e in trace.events):
                executed.append(index)
            alarms += not outcome.defective and outcome.claim == "FAIL"
            expired += outcome.result == "expired"
            unresolved += trace.recovery == "unresolved"
            recovered += trace.recovery == "effect_observed"
            # All judges require independent journal evidence. Only proofs
            # for the same seeded instance and requirement collapse together.
            if trace.reconciled and outcome.result in {"verified_FAIL", "verified_PASS"}:
                coverage.add(index)
                if outcome.found:
                    hits[index] = min(hits.get(index, math.inf), outcome.finished - self.started)
            else:
                incomplete += 1
        defects = sum(defective for _, defective in self.cases)
        target = math.ceil(self.settings.target * defects)
        reached = len(hits) >= target
        models = [event for event in events if event.kind == "model"]
        return {
            "arm": self.arm,
            "regime": self.regime,
            "cases": len(self.cases),
            "stopped": self.meter.stopped,
            "attempts": len(self.attempts),
            "verified_cases": len(coverage),
            "coverage": ratio(len(coverage), len(self.cases)),
            "incomplete_attempts": incomplete,
            "expired": expired,
            "unresolved_writes": unresolved,
            "observed_after_loss": recovered,
            "duplicate_work": len(executed) - len(set(executed)),
            "queue_seconds": sum(a.queue_seconds for a in self.attempts),
            "verified_findings": len(hits),
            "recall": ratio(len(hits), defects),
            "target_reached": reached,
            "target_seconds": sorted(hits.values())[target - 1] if reached else None,
            "false_alarms": alarms,
            "calls": len(events),
            "tools": len(events) - len(models),
            "verification_calls": sum(e.name in {"read_evidence", "verify"} for e in events),
            "model_calls": len(models),
            "retries": sum(e.retries for e in events),
            "tokens": total(e.tokens for e in models),
            "charged_tokens": self.meter.charged_tokens,
            "cost": total(e.cost for e in models),
            "coordination_calls": len(self.planner.events),
            "coordination_tokens": total(e.tokens for e in self.planner.events),
            "coordination_cost": total(e.cost for e in self.planner.events),
        }


async def compare(arms, regimes, settings, **models):
    return [await Batch(arm, regime, settings, **models).run() for regime in regimes for arm in arms]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", choices=ARMS)
    parser.add_argument("--regime", choices=REGIMES)
    for name, default in asdict(DEFAULTS).items():
        parser.add_argument("--" + name.replace("_", "-"), type=type(default), default=default)
    for role in ("coordinator", "worker"):
        parser.add_argument(f"--{role}-endpoint")
        parser.add_argument(f"--{role}-revision")
    args = parser.parse_args()
    models = {}
    try:
        settings = Settings(**{key: vars(args)[key] for key in asdict(DEFAULTS)})
        for role in ("coordinator", "worker"):
            url, revision = (vars(args)[f"{role}_{key}"] for key in ("endpoint", "revision"))
            if bool(url) != bool(revision):
                parser.error("Provide each endpoint with its revision")
            if url:
                models[role] = Endpoint(url, revision)
    except ValueError as error:
        parser.error(str(error))
    reports = asyncio.run(
        compare([args.arm] if args.arm else ARMS, [args.regime] if args.regime else REGIMES, settings, **models)
    )
    print(json.dumps({"schema": "orders.teams/v1", "settings": asdict(settings), "reports": reports}))


if __name__ == "__main__":
    main()
