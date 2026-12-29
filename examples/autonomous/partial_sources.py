"""Read the empty counter once, then recover the contract for the released seat."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from feature_cycle import BUILD, FEATURE, PINS, Counter

from qa_autonomous.feature.agent import FeatureAgent
from qa_autonomous.feature.audit_inputs import collect, from_feature
from qa_autonomous.feature.design import TableDesigner
from qa_autonomous.feature.workflow import Workflow
from qa_autonomous.sdk.design import Feature, Source
from qa_autonomous.sdk.messages import digest, utc_now
from qa_runtime.evidence import EvidenceScope, RunStore, journal_io


def snapshot(available: bool) -> Feature:
    contract = Source(
        ref="b",
        revision="r4",
        kind="contract",
        excerpt="Include released seats in the preview." if available else "",
        unavailable=None if available else "offline",
    )
    data = FEATURE.model_dump()
    data["sources"] += (contract,)
    empty, released = data["objectives"]
    empty["source_pins"] = tuple(PINS.items())
    released["source_pins"] = (*empty["source_pins"], ("b", "r4"))
    return Feature.model_validate(data)


async def run(directory: Path):
    store = RunStore(directory)
    scope = EvidenceScope(
        product="tickets", profile="local", profile_digest=digest(PINS), registry_digest=digest(BUILD)
    )
    await journal_io(store.initialize, scope)
    host = Counter(store)
    agent = FeatureAgent(host.snapshot, TableDesigner(), host.inventory, host.execution)
    flow = None
    reports = []
    for available in (False, True):
        host.feature = snapshot(available)
        pins = PINS | {"b": "r4"} if available else PINS
        task = await agent.inspect("tickets")
        subjects = {c.name: f"seat-{c.vector.values[0].value}" for c in task.design.proposal.cases}
        plan = from_feature(task, run="trial", build=BUILD, pins=pins, subjects=subjects)
        flow = Workflow(audit=plan, budget=4) if flow is None else flow.update(flow.audit.revised(plan), utc_now())
        step = flow.next(utc_now())
        if step.stage != "execute":
            break
        host.audit = flow.audit
        result = (await agent.execute(plan.run, task, observe=step.targets, pins=pins)).result
        audit = collect(flow.audit, task, result, oracle=host.oracle, verify=host.verify, now=utc_now())
        if audit.review(utc_now()).stage == "explore":
            audit = audit.skip_exploration("The fixture exposes only these two counters.", utc_now())
        flow = flow.update(audit, utc_now())
        reports.append(flow.report(utc_now()))
    return reports


if __name__ == "__main__":
    with TemporaryDirectory() as path:
        for report in asyncio.run(run(Path(path))):
            print(report.text())
