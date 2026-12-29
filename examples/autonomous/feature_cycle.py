"""Follow host decisions for a synthetic ticket counter. No model or network."""

import argparse
import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from qa_autonomous.core.state import after
from qa_autonomous.feature.agent import FeatureAgent
from qa_autonomous.feature.audit import Audit, Report
from qa_autonomous.feature.audit_inputs import collect, from_feature
from qa_autonomous.feature.catalog import Inventory
from qa_autonomous.feature.design import TableDesigner
from qa_autonomous.feature.fixtures import Lease
from qa_autonomous.feature.runner import Executor, Observation
from qa_autonomous.sdk.design import Binding, Factor, Feature, Objective, Source
from qa_autonomous.sdk.messages import digest, utc_now
from qa_runtime.contracts import CommandResult
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import EvidenceScope, RunStore, journal_io

PINS = {"rule": "r3", "change": "c8"}
BUILD = "counter-8"
FEATURE = Feature(
    schema="qa.feature/v1",
    key="tickets",
    title="Show availability after a seat is released",
    revision="v8",
    sources=(
        Source(ref="rule", kind="requirement", revision="r3", excerpt="Offer a ticket exactly when seats remain."),
        Source(ref="change", kind="change", revision="c8", excerpt="The availability preview now uses a cache."),
    ),
    objectives=tuple(
        Objective(
            name=name,
            source="rule",
            capability=name,
            factors=(Factor(name="seats", location="state", levels=(seats,)),),
        )
        for name, seats in (("empty", 0), ("released", 1))
    ),
)


class Counter:
    """The preview refreshes its cache after returning the previous value once."""

    def __init__(self, store, feature=FEATURE):
        self.store = store
        self.feature = feature
        self.cached = None
        self.reproduce = False

    async def snapshot(self, key):
        return self.feature

    async def inventory(self, design):
        def bind(name):
            op = "counter.first_preview" if self.reproduce and name == "released" else "counter.preview"
            return Binding(capability=name, operation=op, definition_sha256=digest(op))

        return Inventory(tuple(bind(o.name) for o in self.feature.objectives), (), ())

    @asynccontextmanager
    async def execution(self, task):
        self.bindings = task.inventory
        yield Executor(self, task.inventory, "local")

    async def ready(self, feature):
        return BUILD

    async def acquire(self, run, case, target):
        self.state = target
        return Lease(
            run=run, case=case, subject=f"seat-{target.as_dict()['seats']}", generation=1, expires=after(utc_now(), 60)
        )

    async def current(self, lease):
        return self.state

    async def release(self, lease, *, quarantine):
        self.state = None

    def oracle(self, objective, vector):
        return vector.values[0].value > 0

    async def read(self, lease, objective, vector):
        binding = self.bindings.resolve(objective.capability)
        params = {"scope": self.audit.scope(lease.case), "subject": lease.subject, "vector": vector.key}
        attempt = await journal_io(self.store.begin, binding.operation, params)
        seats = self.state.as_dict()["seats"]
        if binding.operation == "counter.first_preview":
            self.cached = 0
        if self.cached is not None:
            seats, self.cached = self.cached, None
        result = CommandResult.success(
            command=f"invoke {binding.operation}",
            run_id=attempt.attempt_id,
            environment="local",
            started_at=attempt.started_at,
            finished_at=datetime.now(UTC),
            duration_ms=0,
            result={"available": seats != 0},
        )
        await journal_io(self.store.finish, attempt, result)
        record = await journal_io(self.store.get, attempt.attempt_id)
        return Observation(
            attempt=record.attempt_id,
            subject=lease.subject,
            vector=vector.key,
            build=BUILD,
            operation=binding.operation,
            definition=binding.definition_sha256,
            value=record.result.result["available"],
            evidence=digest(record.payload()),
        )

    def verify(self, scope, reading):
        record = self.store.get(reading.attempt)
        if (
            record.input != {"scope": scope, "subject": reading.subject, "vector": reading.vector}
            or record.operation_id != reading.operation
            or digest(record.payload()) != reading.evidence
            or not record.result
            or record.result.exit_code
            or record.result.result["available"] is not reading.value
        ):
            return None
        timestamp = record.result.finished_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        return timestamp, after(timestamp, 60)


async def run(directory: Path, *, budget: int = 12, partial: bool = False) -> Report:
    feature, pins = FEATURE, PINS
    if partial:
        # The second requirement is verified but has no approved test vector yet.
        waitlist = Source(ref="waitlist", kind="requirement", revision="r4", excerpt="Notify the next waiting visitor.")
        feature = FEATURE.model_copy(update={"sources": (*FEATURE.sources, waitlist)})
        pins = {**PINS, "waitlist": "r4"}
    store = RunStore(directory)
    await journal_io(
        store.initialize,
        EvidenceScope(product="tickets", profile="local", profile_digest=digest(pins), registry_digest=digest(BUILD)),
    )
    host = Counter(store, feature)
    agent = FeatureAgent(host.snapshot, TableDesigner(), host.inventory, host.execution)
    audit = Audit(run="sample", revision="v8", build=BUILD, pins=tuple(pins.items()))
    step = audit.next(utc_now())
    steps = []
    for _ in range(budget):
        steps.append(step)
        if step.stage == "sources":
            feature = await agent.snapshot("tickets")
            audit = audit.model_copy(update={"sources": feature.sources})
        elif step.stage == "criteria":
            analysis = await agent.designer.analyze(feature)
            updated = audit.model_copy(update={"criteria": analysis.requirements, "questions": analysis.questions})
            if updated == audit:
                return audit.report(utc_now(), steps=tuple(steps), stop="NO_PROGRESS")
            audit = updated
        elif step.stage == "design":
            # Recreate the first preview after release for each independent observation.
            host.reproduce = any(t.subject == "seat-1" and t.check in step.targets for t in audit.targets)
            task = await agent.inspect(feature.key)
            subjects = {c.name: f"seat-{c.vector.values[0].value}" for c in task.design.proposal.cases}
            # A second subject is reserved for an independent exploration in the partial example.
            available = {k: v for k, v in subjects.items() if not partial or audit.exploration or v == "seat-0"}
            revised = from_feature(task, run=audit.run, build=BUILD, pins=pins, subjects=available)
            updated = audit.revised(revised)
            if updated == audit:
                return audit.report(utc_now(), steps=tuple(steps), stop="NO_PROGRESS")
            audit = updated
        elif step.stage in {"execute", "explore"}:
            selected = step.targets
            # Recheck the disputed cache behavior with the new binding and its own journal references.
            question = "Does the first preview reflect the release?" if host.reproduce else None
            if step.stage == "explore":
                if partial:
                    question = "Does a second counter offer the remaining seat?"
                    expanded = from_feature(task, run=audit.run, build=BUILD, pins=pins, subjects=subjects)
                    audit = audit.revised(expanded)
                else:
                    question = "Can an empty cache entry survive a seat release?"
                    host.cached = 0
                selected = tuple(t.check for t in audit.targets if t.subject == "seat-1")
                if not selected:
                    return audit.report(utc_now(), steps=tuple(steps), stop="EXPLORATION_BLOCKED")
            host.audit = audit
            stop = "EXECUTION_UNAVAILABLE"
            try:
                assessment = await agent.execute(audit.run, task, observe=selected)
                if not assessment.result:
                    return audit.report(utc_now(), steps=tuple(steps), stop="EXECUTION_BLOCKED")
                stop = "EVIDENCE_UNAVAILABLE"
                updated = collect(
                    audit,
                    task,
                    assessment.result,
                    oracle=host.oracle,
                    verify=host.verify,
                    now=utc_now(),
                    question=question,
                )
                records = await journal_io(store.records)
                if {digest(r.payload()) for r in records} != {ref for fact in updated.facts for ref in fact.refs}:
                    return audit.report(utc_now(), steps=tuple(steps), stop="UNVERIFIED_EVIDENCE")
            except RuntimeFailure as error:
                return audit.report(utc_now(), steps=tuple(steps), stop=error.code)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                return audit.report(utc_now(), steps=tuple(steps), stop=stop)
            if updated == audit or (question and not updated.exploration):
                return updated.report(utc_now(), steps=tuple(steps), stop="NO_PROGRESS")
            audit = updated
        elif step.stage == "audit":
            step = audit.review(utc_now())
            continue
        else:
            return audit.report(utc_now(), steps=tuple(steps))
        step = audit.next(utc_now())
    return audit.report(utc_now(), steps=tuple(steps), stop="BUDGET_EXHAUSTED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--partial", action="store_true", help="Leave the waitlist requirement without a scenario.")
    args = parser.parse_args()
    with TemporaryDirectory() as path:
        print(asyncio.run(run(Path(path), partial=args.partial)).text())
