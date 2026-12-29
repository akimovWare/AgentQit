"""Reopen a ticket-counter check and ask an independent local reviewer twice."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from feature_cycle import BUILD, PINS, Counter

from qa_autonomous.feature.agent import FeatureAgent
from qa_autonomous.feature.audit import Report
from qa_autonomous.feature.audit_inputs import collect, from_feature
from qa_autonomous.feature.design import TableDesigner
from qa_autonomous.feature.workflow import Auditor, Objection, Proposal, Review, Workflow
from qa_autonomous.sdk.messages import digest, utc_now
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import EvidenceScope, RunStore, journal_io


async def reviewer(screen: Report) -> Review:
    """A fake provider sees the actual pending report and no execution handle."""
    first = screen.checks[0]
    if not screen.challenges:
        return Review(
            snapshot=digest(screen),
            decision=Objection(check=first.target.check, ref=first.evidence.refs[0], reason="Repeat on a fresh lease."),
        )
    return Review(snapshot=digest(screen), decision="approve")


async def run(directory: Path, auditor: Auditor = reviewer) -> Report:
    store = RunStore(directory)
    await journal_io(
        store.initialize,
        EvidenceScope(product="tickets", profile="local", profile_digest=digest(PINS), registry_digest=digest(BUILD)),
    )
    host = Counter(store)
    agent = FeatureAgent(host.snapshot, TableDesigner(), host.inventory, host.execution)
    task = await agent.inspect("tickets")
    subjects = {c.name: f"seat-{c.vector.values[0].value}" for c in task.design.proposal.cases}
    audit = from_feature(task, run="trial", build=BUILD, pins=PINS, subjects=subjects)
    flow = Workflow(audit=audit, budget=8, independent=True)

    async def observe(flow, selected, question=None):
        host.audit = flow.audit
        assessment = await agent.execute(flow.audit.run, task, observe=selected)
        now = utc_now()
        updated = collect(
            flow.audit, task, assessment.result, oracle=host.oracle, verify=host.verify, now=now, question=question
        )
        return flow.update(updated, now)

    flow = await observe(flow, flow.next(utc_now()).targets)
    now = utc_now()
    flow = flow.update(flow.audit.skip_exploration("Both supported seat counts were checked.", now), now)
    first, second = flow.audit.facts
    try:
        flow.propose(Proposal(stage="explore", check=first.check, ref=first.refs[0]), now)
    except RuntimeFailure as error:
        print("Old observation declined:", error.code)
    question = "Does a new lease show the same availability?"
    flow = flow.discover(second.check, question, now)
    print("New risk:", flow.report(now).questions, flow.report(now).verdict)
    (ref,) = flow.bases(second.check, now)
    flow, step = flow.propose(Proposal(stage="explore", check=second.check, ref=ref), now)
    flow = await observe(flow, step.targets, question)
    flow = await flow.review(auditor)
    flow = Workflow.model_validate_json(flow.model_dump_json())
    step = flow.next(utc_now())
    if step.stage == "execute":
        print("Repeat only:", step.targets)
        # Journal timestamps have one-second resolution. Read strictly after the objection.
        await asyncio.sleep(1)
        flow = await observe(flow, step.targets)
        flow = await flow.review(auditor)
    return flow.report(utc_now())


if __name__ == "__main__":
    with TemporaryDirectory() as path:
        print(asyncio.run(run(Path(path))).text())
