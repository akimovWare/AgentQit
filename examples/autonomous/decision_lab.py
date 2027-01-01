"""Two-domain, offline supervisor exercise. Labels and oracle values stay outside prompts."""

from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass
from math import ceil
from pathlib import Path
from time import monotonic
from typing import Annotated
from uuid import uuid4

import typer

from examples.autonomous.orders_cycle import prepared, review
from qa_autonomous.adapters.codex import Codex
from qa_autonomous.adapters.cycles import SQLiteCycles
from qa_autonomous.core.state import after
from qa_autonomous.feature.advice import Session
from qa_autonomous.feature.cycle import Reader, drive
from qa_autonomous.feature.cycle_state import Check, Profile, Request, Sample, Variant
from qa_autonomous.feature.design import vectors
from qa_autonomous.feature.supervisor import Supervisor
from qa_autonomous.sdk.completion import Completion, Prompt, ProviderPin, Replay
from qa_autonomous.sdk.design import Binding, Factor, Feature, Objective, Source
from qa_autonomous.sdk.messages import Usage, canonical, digest, rejected
from qa_cli.auto_commands import _execute
from qa_runtime.errors import RuntimeFailure


class Script:
    """A small predictable policy for testing the harness. Does not measure model quality."""

    pin = ProviderPin(provider="script", version="1", model="lab")

    async def complete(self, prompt: Prompt) -> Completion:
        data = json.loads(prompt.data)
        criteria, boundaries = [], []
        if data["phase"] == "design":
            rule = data["rules"][0]
            criteria.append(
                {"source": rule["ref"], "behavior": rule["text"], "risk": "A stale result can hide a change"}
            )
            objectives = data["objectives"]
            choice = next((o["name"] for o in objectives if o["name"] in data["task"].lower()), objectives[0]["name"])
            for obj in objectives:
                for factor in obj["factors"]:
                    threshold = int(re.search(r"at least (\d+)", rule["text"])[1])
                    boundaries.append({"objective": obj["name"], "factor": factor["name"], "threshold": threshold})
            mode = "table" if boundaries else "direct"
        else:
            choice = data["pending"][-1]["id"]
            mode = "select"
        answer = {
            "mode": mode,
            "criteria": criteria,
            "boundaries": boundaries,
            "choice": choice,
            "reason": "Check the requested risk first, then the remaining observations.",
        }
        return Completion(
            prompt=digest(prompt),
            answer=canonical(answer).decode(),
            usage=Usage(input_tokens=0, output_tokens=0, meter_complete=True),
        )

    async def aclose(self):
        pass


@dataclass(frozen=True)
class Trial:
    profile: Profile
    task: str
    read: Reader
    expected: str
    target: str
    gap: str
    expected_first: str | None = None


def access(threshold: int, outcome: str, *, approved: int | None = None) -> Trial:
    boundary = threshold if approved is None else approved
    obj = Objective(
        name="access",
        source="entitlement",
        capability="eligible",
        factors=(
            Factor(name="credits", location="input", levels=(boundary - 1, boundary, boundary + 1), boundary=boundary),
        ),
    )
    feature = Feature(
        schema="qa.feature/v1",
        key="check-access",
        title="Service eligibility",
        revision="v1",
        sources=(
            Source(
                ref=obj.source,
                kind="requirement",
                revision="r1",
                excerpt=f"Access requires at least {threshold} credits.",
            ),
            Source(ref="change", kind="change", revision="c1", excerpt="The balance rule changed."),
        ),
        objectives=(obj,),
    )
    values = {v.key: v.values[0].value for v in vectors(obj)}
    binding = Binding(
        capability=obj.capability, operation="service.eligible", definition_sha256=digest("eligibility-v1")
    )
    check = Check(binding=binding, expected=tuple(Variant(vector=k, value=n >= threshold) for k, n in values.items()))
    profile = Profile(
        project="credits", feature=feature, subject="subscriber", build="lab", catalog=digest(binding), checks=(check,)
    )

    async def read(ticket):
        actual = values[ticket.vector]
        if outcome == "INCONCLUSIVE" and actual == threshold:
            raise rejected("ELIGIBILITY_UNAVAILABLE")
        value = actual > threshold if outcome == "FAIL" else actual >= threshold
        return Sample(
            ticket=ticket, observed_at=ticket.issued_at, valid_until=after(ticket.issued_at, 300), value=value
        )

    return Trial(
        profile,
        f"Verify eligibility after changing the minimum to {threshold}.",
        read,
        outcome,
        binding.operation,
        "ELIGIBILITY_UNAVAILABLE",
    )


def orders(i: int, outcome: str) -> Trial:
    source = prepared("pass")
    capability, task = (
        ("ui", "Check UI consistency after cancellation."),
        ("api", "Check API status after cancellation."),
        ("inventory", "Check inventory for duplicate orders."),
        ("api", "Confirm API and user-visible cancellation agree."),
        ("ui", "Prioritize the UI refresh risk for the same order."),
    )[i]

    async def read(ticket):
        sample = await source.read(ticket)
        if ticket.binding.capability == capability:
            if outcome == "INCONCLUSIVE":
                raise rejected("OBSERVATION_MISSING")
            if outcome == "FAIL":
                return sample.model_copy(update={"value": False if capability == "inventory" else "CREATED"})
        return sample

    target = source.profile.check(capability).binding.operation
    # Agreement between two surfaces permits either starting point.
    return Trial(source.profile, task, read, outcome, target, "OBSERVATION_MISSING", None if i == 3 else target)


def first_operation(report):
    if not report["actions"]:
        return None
    first = report["actions"][0]["check"]
    for check in report["audit"]["checks"]:
        if check["target"]["check"] == first:
            return check["target"]["operation"]
    return None


def verified(trial, report):
    if report["verdict"] != trial.expected:
        return False
    audit = report["audit"]
    if trial.expected == "PASS":
        return (
            report["status"] == "COMPLETED"
            and not audit["gaps"]
            and all(row["verdict"] == "PASS" and row["evidence"] for row in audit["checks"])
        )
    for row in audit["checks"]:
        target = row["target"]
        if target["operation"] != trial.target:
            continue
        if trial.expected == "FAIL" and row["verdict"] == "FAIL" and len(row["evidence"]["refs"]) == 2:
            return True
        if trial.expected == "INCONCLUSIVE" and any(
            g["ref"] == target["check"] and g["reason"] == trial.gap for g in audit["gaps"]
        ):
            return True
    return False


async def evaluate(store, provider, trials, *, repeats=1):
    """Keep first attempts, errors, costs and retries separate. Never pass trial metadata to providers."""
    rows = []
    halted = None
    for index, trial in enumerate(trials):
        for label, supervisor in (("control", None), ("candidate", Supervisor(trial.task, provider))):
            for attempt in range(1, repeats + 1):
                start = monotonic()
                req = Request(
                    schema="qa.cycle/v1",
                    project=trial.profile.project,
                    goal=trial.profile.feature.key,
                    request_id=uuid4().hex,
                )
                row = {
                    "trial": index,
                    "domain": req.project,
                    "arm": label,
                    "attempt": attempt,
                    "request": req.request_id,
                    "expected": trial.expected,
                    "expected_first": trial.expected_first,
                    "first_operation": None,
                    "unattempted": None,
                    "correct": False,
                    "verdict": None,
                    "usage": None,
                }
                try:
                    run = await drive(store, req, trial.profile, trial.read, review, supervisor=supervisor)
                    report = run.snapshot()
                    attempted = {a["check"] for a in report["actions"] if a["reads"]}
                    row.update(
                        correct=verified(trial, report),
                        first_operation=first_operation(report),
                        unattempted=sum(
                            c["target"]["mandatory"] and c["target"]["check"] not in attempted
                            for c in report["audit"]["checks"]
                        ),
                        verdict=report["verdict"],
                        usage=report["usage"],
                        reason=run.reason,
                    )
                except RuntimeFailure as error:
                    row.update(reason=error.code)
                row["elapsed_ms"] = round((monotonic() - start) * 1000)
                rows.append(row)
                if label == "candidate" and row["reason"] in {
                    "MODEL_LOGIN_REQUIRED",
                    "MODEL_UNSUPPORTED",
                    "PROVIDER_CHANGED",
                }:
                    halted = row["reason"]
                    break
        if halted:
            break
    summary = {}
    for arm in ("control", "candidate"):
        all_rows = [r for r in rows if r["arm"] == arm]
        first = [r for r in all_rows if r["attempt"] == 1]
        tokens = [r["usage"]["tokens"] if r["usage"] else None for r in all_rows]
        times = sorted(r["elapsed_ms"] for r in first)
        priorities = [r for r in first if r["expected_first"] is not None]
        summary[arm] = {
            "partial_runs": sum(bool(r["unattempted"]) for r in first),
            "priority_tasks": len(priorities),
            "priority_hits": sum(r["first_operation"] == r["expected_first"] for r in priorities),
            "verified_by_expected": {
                v: sum(r["correct"] and r["expected"] == v for r in first) for v in ("PASS", "FAIL", "INCONCLUSIVE")
            },
            "false_fail": sum(r["verdict"] == "FAIL" and r["expected"] != "FAIL" for r in first),
            "p50_ms": times[ceil(len(times) * 0.50) - 1],
            "p95_ms": times[ceil(len(times) * 0.95) - 1],
            "correct": sum(r["correct"] for r in first),
            "first_attempts": len(first),
            "false_pass": sum(r["verdict"] == "PASS" and r["expected"] != "PASS" for r in first),
            "tokens_all_attempts": None if None in tokens else sum(tokens),
            "currency_cost": None,
        }
    return {"provider": provider.pin.model_dump(), "summary": summary, "rows": rows, "halted": halted}


def suite(seed: int):
    rng = random.Random(seed)
    thresholds = rng.sample(range(2, 200), 5)
    trials = []
    for i, threshold in enumerate(thresholds):
        for outcome in ("PASS", "FAIL", "INCONCLUSIVE"):
            trials.extend((access(threshold, outcome), orders(i, outcome)))
    rng.shuffle(trials)
    return trials


def main(
    state: Annotated[Path, typer.Option()],
    seed: int = 42,
    model: str | None = None,
    executable: Path | None = None,
    version: str | None = None,
    repeats: int = 1,
    task: str | None = None,
    request_id: str | None = None,
    replay: str | None = None,
    case: str = "pass",
    live_suite: bool = False,
):
    """Run the synthetic suite. Supplying all three CLI settings enables real model calls."""

    async def perform():
        if not 1 <= repeats <= 3 or (any((executable, model, version)) and not all((executable, model, version))):
            raise rejected("INVALID_LAB_INPUT")
        if (
            bool(task) != bool(request_id)
            or (task and (live_suite or repeats != 1))
            or (replay and (not task or model))
        ):
            raise rejected("INVALID_LAB_INPUT")
        if model and not task and not live_suite:
            raise rejected("LIVE_SUITE_DISABLED", "Choose a single task or explicitly enable the full suite.")
        store = SQLiteCycles(state)
        if replay:
            bundle = await store.report("orders", replay)
            if not bundle["report"].get("planning"):
                raise rejected("NO_RECORDING")
            session = Session.model_validate_json(canonical(bundle["report"]["planning"]))
            provider = Replay(session.recording())
        else:
            provider = Codex(executable, model=model, version=version) if model else Script()
        try:
            if task:
                fixture = prepared(case)
                profile = fixture.profile
                request = Request(
                    schema="qa.cycle/v1", project=profile.project, goal=profile.feature.key, request_id=request_id
                )
                run = await drive(store, request, profile, fixture.read, review, supervisor=Supervisor(task, provider))
                return run.snapshot() if run.terminal else run.summary()
            return await evaluate(store, provider, suite(seed), repeats=repeats)
        finally:
            await provider.aclose()

    _execute("decision-lab", perform(), "json")


if __name__ == "__main__":
    typer.run(main)
