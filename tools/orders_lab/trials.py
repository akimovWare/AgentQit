"""Reproducible paired trials. Only aggregate counters leave the process."""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .cases import TASKS, channel, replay, target
from .events import Trace, TracedClient
from .models import Endpoint, Scripted
from .runner import call, evidence, fixture
from .scoring import InfrastructureError, MissingEvidence, cancellation, journal_facts, score

JUDGES = {"ui": cancellation, "replay": replay, "target": target}


@dataclass(frozen=True)
class Outcome:
    trace: Trace
    defective: bool
    claim: str | None
    result: str
    finished: float

    @property
    def found(self):
        return self.defective and self.result == "verified_FAIL"


async def run_trial(trace: Trace, defective: bool, model, *, client_factory=TracedClient) -> Outcome:
    claim = None
    result = "infrastructure_error"
    try:
        async with (
            asyncio.timeout_at(asyncio.get_running_loop().time() + trace.deadline_seconds),
            fixture(defective, trace.task) as (raw, origin),
        ):
            client = client_factory(raw, trace)
            _, opened = await call(client, "open_session", browser=trace.task == "ui")
            sid = opened["session_id"]
            try:
                try:
                    claim = await model.run(trace, channel(client, sid, origin, trace.task))
                    trace.verdict = claim.verdict if claim else None
                except (TimeoutError, MissingEvidence):
                    claim = None
                page = await evidence(client, sid)
                if not trace.reconcile(page):
                    raise InfrastructureError
                with trace.record("judge", "verify"):
                    result = score(journal_facts(page, sid), claim, JUDGES[trace.task])
            except MissingEvidence:
                result = "missing_evidence"
            finally:
                await call(client, "close_session", session_id=sid)
    except TimeoutError:
        result = "missing_evidence"
    except Exception:
        result = "infrastructure_error"
    return Outcome(trace, defective, claim.verdict if claim else None, result, time.monotonic())


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def total(values):
    values = list(values)
    return None if any(value is None for value in values) else sum(values)


def aggregate(outcomes: list[Outcome], started: float):
    events = [e for outcome in outcomes for e in outcome.trace.events]
    models = [e for e in events if e.kind == "model"]
    tools = [e for e in events if e.kind == "tool"]
    found = [o.finished - started for o in outcomes if o.found]
    claims = sum(o.claim == "FAIL" for o in outcomes)
    defective = sum(o.defective for o in outcomes)
    cost = total(e.cost for e in models)
    return {
        "trials": len(outcomes),
        "defective": defective,
        "verified_findings": len(found),
        "verified_passes": sum(o.result == "verified_PASS" and not o.defective for o in outcomes),
        "precision": ratio(len(found), claims),
        "recall": ratio(len(found), defective),
        "false_alarms": sum(not o.defective and o.claim == "FAIL" for o in outcomes),
        "unsupported": sum(o.result == "unsupported" for o in outcomes),
        "inconclusive": sum(o.result in {"missing_evidence", "infrastructure_error"} for o in outcomes),
        "infrastructure_errors": sum(o.result == "infrastructure_error" for o in outcomes),
        "first_verified_seconds": min(found, default=None),
        "model_calls": len(models),
        "tool_calls": len(tools),
        "rejected_calls": sum(e.status == "rejected" for e in tools),
        "reconciled_operations": total(o.trace.reconciled for o in outcomes),
        "tokens": total(e.tokens for e in models),
        "retries": sum(e.retries for e in events),
        "cost": cost,
        "cost_per_finding": ratio(cost, len(found)) if cost is not None else None,
    }


async def experiment(model, seed, deadline, tasks=tuple(TASKS)):
    experiment_id = uuid4().hex
    cases = [(task, defect) for task in tasks for defect in (False, True)]
    random.Random(seed).shuffle(cases)
    started = time.monotonic()
    outcomes = []
    for task, defective in cases:
        trace = Trace(experiment_id, task, "candidate", model.revision, seed, deadline)
        outcomes.append(await run_trial(trace, defective, model))
    return aggregate(outcomes, started)


def check_baseline(summary: dict, seed: int, deadline: int) -> None:
    """Compare only the scripted control. Polling and elapsed time vary by host."""
    baseline = json.loads(Path(__file__).with_name("baseline.json").read_text())
    control = {
        "tasks": list(TASKS),
        "harness": Trace.harness,
        "prompt": Trace.prompt,
        "candidate": Scripted.revision,
        "seed": seed,
        "deadline_seconds": deadline,
    }
    if baseline["schema"] != "orders.baseline/v1" or baseline["control"] != control:
        raise ValueError("Orders control configuration differs from the baseline")
    changed = [key for key, value in baseline["expected"].items() if summary.get(key) != value]
    if changed:
        raise ValueError("Orders baseline mismatch in " + ", ".join(changed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--deadline", type=int, default=90)
    parser.add_argument("--endpoint")
    parser.add_argument("--revision")
    parser.add_argument("--check-baseline", action="store_true", help="Check the pinned scripted control.")
    args = parser.parse_args()
    if args.check_baseline and args.endpoint:
        parser.error("The baseline requires the scripted control")
    if bool(args.endpoint) != bool(args.revision) or args.deadline <= 0:
        parser.error("Use a positive deadline and specify endpoint and revision together")
    model = Endpoint(args.endpoint, args.revision) if args.endpoint else Scripted()
    summary = asyncio.run(experiment(model, args.seed, args.deadline))
    print(json.dumps({"schema": "orders.trials/v1", "seed": args.seed, "deadline_seconds": args.deadline, **summary}))
    if args.check_baseline:
        try:
            check_baseline(summary, args.seed, args.deadline)
        except ValueError as error:
            raise SystemExit(str(error)) from None
    if isinstance(model, Scripted) and (summary["verified_findings"] != 3 or summary["verified_passes"] != 3):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
