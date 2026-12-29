"""Partial feature snapshots use the real design, admission, journal and audit paths."""

import json
from dataclasses import replace
from pathlib import Path
from runpy import run_path

import pytest
from pydantic import ValidationError

from qa_autonomous.feature.agent import FeatureAgent
from qa_autonomous.feature.audit import Audit, Report
from qa_autonomous.feature.audit_inputs import collect, from_feature
from qa_autonomous.feature.design import TableDesigner, observable_cases
from qa_autonomous.feature.fixtures import State, Transition
from qa_autonomous.feature.runner import Executor
from qa_autonomous.feature.workflow import Basis, Proposal, Review, Workflow
from qa_autonomous.sdk.design import Feature, Gap, Scenario, Value
from qa_autonomous.sdk.messages import digest, utc_now
from qa_autonomous.sdk.stages import Observation, StageEvent, Work, project
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import EvidenceScope, RunStore

EXAMPLE = run_path(str(Path(__file__).parents[2] / "examples/autonomous/feature_cycle.py"))
PINS = EXAMPLE["PINS"]
BASE = tuple(PINS.items())


def snapshot(*, available=False, revision="r4", kind="contract", probe=False):
    data = EXAMPLE["FEATURE"].model_dump()
    data["sources"] += (
        dict(
            ref="b",
            revision=revision,
            kind=kind,
            excerpt="Reserve one seat." if available else "",
            **({} if available else {"unavailable": "offline"}),
        ),
    )
    first, second = data["objectives"]
    first["source_pins"] = BASE
    second["source_pins"] = (*BASE, ("b", "r4"))
    if probe:
        data["objectives"] += (
            dict(first, name="adjacent", capability="adjacent", factors=(dict(first["factors"][0], levels=(2,)),)),
        )
    return data


@pytest.fixture
def local(tmp_path):
    store = RunStore(tmp_path)
    store.initialize(
        EvidenceScope(product="tests", profile="offline", profile_digest=digest(1), registry_digest=digest(2))
    )
    host = EXAMPLE["Counter"](store)
    return FeatureAgent(host.snapshot, TableDesigner(), host.inventory, host.execution), host


def plan(task, pins=PINS, *, reserve_probe=True):
    subjects = {
        case.name: f"seat-{case.vector.values[0].value}"
        for case in task.design.proposal.cases
        if reserve_probe or case.vector.objective != "adjacent"
    }
    return from_feature(task, run="trial", build=EXAMPLE["BUILD"], pins=pins, subjects=subjects)


async def observe(agent, host, task, audit, targets, question=None):
    host.audit = audit
    result = (await agent.execute(audit.run, task, observe=targets, pins=dict(audit.pins))).result
    assert result.verdict == "INCONCLUSIVE"
    assert [row.case for row in result.outcomes] == list(targets)
    assert all(row.verdict == "PASS" and not row.receipts for row in result.outcomes)
    return collect(audit, task, result, oracle=host.oracle, verify=host.verify, now=utc_now(), question=question)


@pytest.mark.anyio
async def test_partial_cycle_revisits_only_b_and_preserves_a(local):
    agent, host = local
    host.feature = Feature.model_validate(snapshot(probe=True))
    task = await agent.inspect("tickets")
    a, b, adjacent = (case.name for case in task.design.proposal.cases)
    assert (await agent.execute("trial", task)).result is None
    audit = plan(task, reserve_probe=False)
    first = audit.next(utc_now())
    assert (first.stage, first.targets) == ("execute", (a,))
    audit = await observe(agent, host, task, audit, first.targets)
    assert audit.next(utc_now()).stage == "explore"
    with pytest.raises(RuntimeFailure):
        audit.skip_exploration("Stop now", utc_now())
    audit = audit.revised(plan(task))
    audit = await observe(agent, host, task, audit, (adjacent,), "Does a second counter agree?")
    now = utc_now()
    assert audit.next(now).stage == "audit"
    report = audit.report(now)
    assert report.verdict == "INCONCLUSIVE"
    assert audit.review(now) == report.next
    assert report.next.stage == "design" and report.next.targets == ("b",)
    assert Gap(reason="unavailable_source", ref="b") in report.gaps
    assert "b@r4" in report.text() and "offline" in report.text()
    assert Report.model_validate_json(report.model_dump_json()) == report
    audit = Audit.model_validate_json(audit.model_dump_json())
    host.feature = Feature.model_validate(snapshot(available=True, probe=True))
    refreshed = await agent.inspect("tickets")
    revised = audit.revised(plan(refreshed, PINS | {"b": "r4"}))
    assert revised.scope(a) == audit.scope(a)
    step = revised.next(now)
    assert (step.stage, step.targets) == ("execute", (b,))
    done = await observe(agent, host, refreshed, revised, step.targets)
    assert done.report(utc_now()).verdict == "PASS"
    assert [f.check for f in done.facts] == [a, adjacent, b]
    assert done.facts[:2] == audit.facts
    records = host.store.records()
    assert len(records) == 3 and {r.input["subject"] for r in records} == {"seat-0", "seat-1", "seat-2"}
    assert {digest(r.payload()) for r in records} == {ref for fact in done.facts for ref in fact.refs}


@pytest.mark.anyio
@pytest.mark.parametrize("issue", ["dependent", "mixed", "implicit", "global", "deleted", "restored", "tampered"])
async def test_denied_before_any_execution(local, issue):
    agent, host = local
    data = snapshot()
    if issue == "implicit":
        del data["objectives"][0]["source_pins"]
    if issue == "global":
        data["incomplete"] = True
    host.feature = Feature.model_validate(data)
    task = await agent.inspect("tickets")
    a, b = (case.name for case in task.design.proposal.cases)
    selection = {"dependent": (b,), "mixed": (a, b)}.get(issue, (a,))
    if issue == "deleted":
        host.feature = EXAMPLE["FEATURE"]
    elif issue == "restored":
        host.feature = Feature.model_validate(snapshot(available=True))
    elif issue == "tampered":
        data["objectives"][1]["source_pins"] = BASE
        task = replace(task, feature=Feature.model_validate(data))
    else:
        assert b not in plan(task).next(utc_now()).targets
        with pytest.raises(RuntimeFailure):
            await Executor(host, task.inventory, "local").run(
                "trial", task.feature, task.design, observe=selection, pins=PINS
            )

    def denied(prepared):
        pytest.fail("No execution context may open")

    with pytest.raises(RuntimeFailure) as error:
        await replace(agent, execution=denied).execute("trial", task, observe=selection, pins=PINS)
    if issue in {"deleted", "restored"}:
        assert error.value.code == "SOURCE_MOVED"
    if issue == "tampered":
        assert error.value.code == "PREPARED_TASK_CHANGED"
    assert not host.store.records()


@pytest.mark.anyio
async def test_other_revision_cannot_satisfy_an_old_assignment(local):
    agent, host = local
    host.feature = Feature.model_validate(snapshot())
    task = await agent.inspect("tickets")
    a, b = (case.name for case in task.design.proposal.cases)
    audit = await observe(agent, host, task, plan(task), (a,))
    returned = snapshot(available=True, revision="r5")
    with pytest.raises(ValidationError):
        Feature.model_validate(returned)
    returned["objectives"][1]["source_pins"] = (*BASE, ("b", "r5"))
    host.feature = Feature.model_validate(returned)
    with pytest.raises(RuntimeFailure) as error:
        await agent.execute("trial", task, observe=(a,), pins=PINS)
    assert error.value.code == "SOURCE_MOVED"
    fresh = await agent.inspect("tickets")
    for pins in (PINS, PINS | {"b": "r4"}):
        refused = audit.revised(plan(fresh, pins))
        assert refused.next(utc_now()).stage == "sources"
        assert refused.report(utc_now()).verdict == "INCONCLUSIVE"
    authorized = audit.revised(plan(fresh, PINS | {"b": "r5"}))
    assert authorized.next(utc_now()).targets == (b,)
    assert len(host.store.records()) == 1


@pytest.mark.anyio
async def test_unavailable_primary_is_never_an_oracle(local):
    agent, host = local
    data = snapshot(kind="requirement")
    data["objectives"][1]["source"] = "b"
    host.feature = Feature.model_validate(data)
    task = await agent.inspect("tickets")
    assert [r.source for r in task.design.analysis.requirements] == ["rule"]
    assert [c.vector.objective for c in task.design.proposal.cases] == ["empty"]
    assert plan(task).next(utc_now()).stage == "execute"
    assert plan(task).review(utc_now()).targets[-1] == "b"
    case = task.design.proposal.cases[0]
    with pytest.raises(ValidationError):
        Scenario.model_validate(case.model_dump() | {"source_pins": BASE})


@pytest.mark.parametrize(
    "pins",
    [
        (("change", "c8"),),
        (("rule", "r3"),),
        (*BASE, ("rule", "r3")),
        (*BASE, ("unknown", "r4")),
        (*BASE, ("b", "old")),
        (("rule", 3), ("change", "c8")),
    ],
)
def test_host_must_pin_the_oracle_and_change_and_only_known_revisions(pins):
    data = snapshot()
    data["objectives"][0]["source_pins"] = pins
    with pytest.raises(ValidationError):
        Feature.model_validate_json(json.dumps(data))


def test_strict_wire_and_legacy_digest():
    example = Path(__file__).parents[2] / "examples/autonomous/pass-check.json"
    old = Feature.model_validate_json(example.read_bytes())
    assert old.ref == "9ab7f473c7e6fd90445454bc57dc7c88f805a3180e0489d32425a7e2c260fcd0"
    assert "unavailable" not in old.model_dump_json() and "source_pins" not in old.model_dump_json()
    current = Feature.model_validate(snapshot())
    assert Feature.model_validate_json(current.model_dump_json()) == current
    for extra in ({"excerpt": "Stale content"}, {"unavailable": False}, {"available": True}):
        data = snapshot()
        data["sources"][-1].update(extra)
        with pytest.raises(ValidationError):
            Feature.model_validate_json(json.dumps(data))
    with pytest.raises(ValidationError):
        Feature.model_validate_json(current.model_dump_json().replace("qa.feature/v1", "qa.feature/v2"))
    with pytest.raises(ValidationError):
        Feature.model_validate_json(
            current.model_dump_json().replace('"source_pins":', '"source_pins":[],"source_pins":')
        )


@pytest.mark.anyio
async def test_designer_cannot_shorten_a_host_assignment(local):
    agent, host = local
    host.feature = Feature.model_validate(snapshot())

    class Substitution(TableDesigner):
        async def analyze(self, feature):
            source = feature.sources[-1]
            assert source.unavailable == "offline" and not source.excerpt
            # Even an in-process adapter that bypasses frozen models only gets its own copy.
            object.__setattr__(feature.objectives[1], "source_pins", BASE)
            return await super().analyze(feature)

    agent = replace(agent, designer=Substitution())
    task = await agent.inspect("tickets")
    a, b = (case.name for case in task.design.proposal.cases)
    assert task.feature.objectives[1].source_pins == (*BASE, ("b", "r4"))
    assert plan(task).next(utc_now()).targets == (a,)
    with pytest.raises(RuntimeFailure):
        await agent.execute("trial", task, observe=(b,), pins=PINS)
    assert not host.store.records()


@pytest.mark.anyio
async def test_dropping_an_unavailable_source_cannot_close_a_gap(local):
    agent, host = local
    host.feature = Feature.model_validate(snapshot())
    task = await agent.inspect("tickets")
    audit = plan(task)
    captured = await observe(agent, host, task, audit, audit.next(utc_now()).targets)
    stripped = captured.model_copy(update={"gaps": ()})
    assert stripped.next(utc_now()).stage == "sources"
    data = snapshot()
    data["objectives"] = data["objectives"][:1]
    data["sources"] = data["sources"][:2]
    host.feature = Feature.model_validate(data)
    other = plan(await agent.inspect("tickets"))
    dropped = captured.revised(other).revised(other)
    assert dropped.next(utc_now()).stage == "sources"
    assert Gap(reason="unverified_source", ref="b") in dropped.gaps
    with pytest.raises(RuntimeFailure):
        dropped.skip_exploration("Nothing more to check.", utc_now())


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["change", "context", "contract"])
async def test_changed_dependency_retires_only_the_affected_fact(local, kind):
    agent, host = local
    data = snapshot(available=True, kind=kind)
    host.feature = Feature.model_validate(data)
    task = await agent.inspect("tickets")
    pins = PINS | {"b": "r4"}
    first = plan(task, pins)
    a, b = first.next(utc_now()).targets
    first = await observe(agent, host, task, first, (a,))
    first = await observe(agent, host, task, first, (b,))
    data["sources"][-1].update(revision="r5", excerpt="Keep two seats.")
    data["objectives"][1]["source_pins"] = (*BASE, ("b", "r5"))
    host.feature = Feature.model_validate(data)
    fresh = await agent.inspect("tickets")
    revised = first.revised(plan(fresh, PINS | {"b": "r5"}))
    assert revised.scope(a) == first.scope(a) and revised.scope(b) != first.scope(b)
    assert revised.next(utc_now()).targets == (b,)
    assert revised.facts == first.facts and revised.retired == first.facts[1].refs
    assert revised.report(utc_now()).checks[0].evidence == first.facts[0]
    with pytest.raises(RuntimeFailure):
        revised.record(first.facts[1])


@pytest.mark.anyio
async def test_invalid_or_absent_input_stops_before_model_and_zero_is_a_value(local):
    agent, host = local

    class Unreachable(TableDesigner):
        async def analyze(self, feature):
            pytest.fail("No unverified material can reach a designer")

    data = snapshot()
    data["sources"][0].update(unavailable="denied", excerpt="")
    host.feature = Feature.model_validate(data)
    with pytest.raises(RuntimeFailure) as error:
        await replace(agent, designer=Unreachable()).inspect("tickets")
    assert error.value.code == "INCOMPLETE_SOURCES"
    data = snapshot()
    host.feature = Feature.model_validate(data)
    a, change, b = host.feature.sources
    invalid = b.model_copy(update={"excerpt": "Stale text"})
    host.feature = host.feature.model_copy(update={"sources": (a, change, invalid)})
    with pytest.raises(RuntimeFailure):
        await replace(agent, designer=Unreachable()).inspect("tickets")
    host.feature = Feature.model_validate(data)
    task = await agent.inspect("tickets")
    audit = plan(task)
    good = await observe(agent, host, task, audit, audit.next(utc_now()).targets)
    assert good.facts[0].actual == "False" and good.facts[0].substantive


@pytest.mark.anyio
async def test_no_assignment_and_unverified_pins_stay_closed(local):
    agent, host = local
    data = snapshot()
    for obj in data["objectives"]:
        del obj["source_pins"]
    host.feature = Feature.model_validate(data)
    task = await agent.inspect("tickets")
    assert plan(task).next(utc_now()).stage == "sources"
    with pytest.raises(RuntimeFailure):
        await agent.execute("trial", task, observe=(task.design.proposal.cases[0].name,))
    host.feature = Feature.model_validate(snapshot())
    task = await agent.inspect("tickets")
    for pins in ({}, {"rule": "r3"}, PINS | {"change": "c0"}, PINS | {"unknown": "r1"}):
        assert plan(task, pins).next(utc_now()).stage == "sources"
    assert not host.store.records()


@pytest.mark.anyio
async def test_legacy_stamp_and_selection_cannot_be_used_to_strip_gaps(local):
    agent, host = local
    old = await agent.inspect("tickets")
    assert old.stamp == digest([old.feature.ref, old.design.ref, [], [digest(b) for b in old.inventory.available]])
    assert observable_cases(old.design, old.design.gaps) == old.design.proposal.cases
    host.feature = Feature.model_validate(snapshot())
    task = await agent.inspect("tickets")
    assert not observable_cases(task.design, task.design.gaps)
    assert task.stamp != old.stamp
    changed = replace(task, inventory=replace(task.inventory, gaps=(Gap(reason="unknown", ref="released"),)))
    assert changed.stamp != task.stamp
    with pytest.raises(RuntimeFailure) as error:
        plan(changed)
    assert error.value.code == "PREPARED_TASK_CHANGED"
    with pytest.raises(RuntimeFailure) as error:
        await agent.execute("trial", changed, observe=(task.design.proposal.cases[0].name,))
    assert error.value.code == "PREPARED_TASK_CHANGED"


@pytest.mark.anyio
async def test_partial_read_cannot_use_an_available_write_transition(local):
    agent, host = local
    host.feature = Feature.model_validate(snapshot())
    task = await agent.inspect("tickets")
    move = Transition(capability="empty", delta=(Value(name="seats", value=-1),), max_units=1)

    async def current(lease):
        return State.of({"seats": 1})

    async def denied(intent):
        pytest.fail("A selected read cannot prepare a fixture")

    host.current, host.authorize = current, denied
    executor = Executor(host, task.inventory, "local", transitions=(move,))
    selection = plan(task).next(utc_now()).targets
    result = await executor.run("trial", task.feature, task.design, observe=selection, pins=PINS)
    assert result.outcomes[0].reason == "NO_PREPARATION_PATH"
    assert not result.outcomes[0].receipts and not host.store.records()


@pytest.mark.anyio
@pytest.mark.parametrize("pins", [None, {}, PINS, PINS | {"b": "r5"}, {"b": "r4", "change": "c8"}])
@pytest.mark.parametrize("full", [False, True])
async def test_restored_text_requires_independent_confirmation_before_any_port(local, pins, full):
    agent, host = local
    host.feature = Feature.model_validate(snapshot(available=True))
    task = await agent.inspect("tickets")
    selection = None if full else (task.design.proposal.cases[1].name,)
    host.audit = plan(task, pins or {})
    assert host.audit.next(utc_now()).stage == "sources"

    def denied(*args):
        pytest.fail("No snapshot, execution context or host call before pin verification")

    host.ready = host.acquire = host.read = denied
    agent = replace(agent, snapshot=denied, execution=denied)
    options = {} if pins is None else {"pins": pins}
    with pytest.raises(RuntimeFailure) as error:
        await agent.execute("trial", task, observe=selection, **options)
    assert error.value.code == "UNVERIFIED_SOURCE"
    with pytest.raises(RuntimeFailure) as error:
        await Executor(host, task.inventory, "local").run(
            "trial", task.feature, task.design, observe=selection, **options
        )
    assert error.value.code == "UNVERIFIED_SOURCE"
    assert not host.store.records()


@pytest.mark.anyio
async def test_workflow_follows_verified_materials_and_reviews_only_after_recovery(local):
    agent, host = local
    host.feature = Feature.model_validate(snapshot())
    task = await agent.inspect("tickets")
    a, b = (case.name for case in task.design.proposal.cases)
    flow = Workflow(audit=plan(task), budget=6, independent=True)
    flow, step = flow.propose(Proposal(stage="execute", check=a), utc_now())
    observed = await observe(agent, host, task, flow.audit, step.targets)
    flow = flow.update(observed, utc_now())
    assert flow.report(utc_now()).verdict == "INCONCLUSIVE"
    assert flow.report(utc_now()).next.targets == ("b",)
    host.feature = Feature.model_validate(snapshot(available=True))
    task = await agent.inspect("tickets")
    flow = flow.update(flow.audit.revised(plan(task, PINS | {"b": "r4"})), utc_now())
    flow = Workflow.model_validate_json(flow.model_dump_json())
    assert flow.next(utc_now()).targets == (b,)
    flow, step = flow.propose(Proposal(stage="execute", check=b), utc_now())
    collected = await observe(agent, host, task, flow.audit, step.targets)
    flow = flow.update(collected.skip_exploration("Both counters were checked.", utc_now()), utc_now())
    assert flow.report(utc_now()).stop == "REVIEW_INCOMPLETE"

    async def approve(screen):
        assert screen.history == collected.facts and not screen.gaps
        return Review(snapshot=digest(screen), decision="approve")

    reviewed = await flow.review(approve)
    assert reviewed.report(utc_now()).verdict == "PASS"
    assert [f.check for f in reviewed.audit.facts] == [a, b]
    assert len(host.store.records()) == 2


@pytest.mark.anyio
async def test_collect_never_extends_reviewer_approval_or_reuses_changed_material(local):
    agent, host = local
    data = snapshot(available=True)
    host.feature = Feature.model_validate(data)
    task = await agent.inspect("tickets")
    pins = PINS | {"b": "r4"}
    initial = plan(task, pins)
    now, later, end, extended = (f"2026-03-16T00:00:{second}Z" for second in ("10", "15", "20", "25"))

    async def read(audit, at, until):
        host.audit = audit
        result = (await agent.execute("trial", task, pins=pins)).result

        def verify(scope, reading):
            assert host.verify(scope, reading)
            return at, until

        return collect(audit, task, result, oracle=host.oracle, verify=verify, now=at)

    async def approve(screen):
        return Review(snapshot=digest(screen), decision="approve")

    ready = (await read(initial, now, end)).skip_exploration("Both counters were checked.", now)
    approved = await Workflow(audit=ready, budget=4, independent=True).review(approve, clock=lambda: now)
    same = approved.update(await read(ready, later, end), later)
    assert same.report(later).verdict == "PASS" and same.report(end).verdict == "INCONCLUSIVE"
    moved = approved.update(await read(ready, later, extended), later)
    assert moved.approved is None and moved.report(later).stop == "REVIEW_INCOMPLETE"
    assert moved.report(later).verdict == moved.report(end).verdict == "INCONCLUSIVE"
    data["sources"][-1]["excerpt"] = "Hold two adjacent seats."
    host.feature = Feature.model_validate(data)
    revised = ready.revised(plan(await agent.inspect("tickets"), pins))
    changed = approved.update(revised, later)
    assert changed.report(later).verdict == "INCONCLUSIVE" and changed.approved is None
    assert changed.next(later).targets == (ready.targets[1].check,)


@pytest.mark.anyio
async def test_partial_sources_demo_uses_one_record_per_counter(tmp_path, monkeypatch):
    folder = Path(__file__).parents[2] / "examples/autonomous"
    monkeypatch.syspath_prepend(str(folder))
    demo = run_path(str(folder / "partial_sources.py"))
    partial, complete = await demo["run"](tmp_path)
    assert partial.verdict == "INCONCLUSIVE" and partial.next.targets == ("b",)
    assert complete.verdict == "PASS" and complete.history[:1] == partial.history
    assert len(complete.history) == len(RunStore(tmp_path).records()) == 2
    assert [r.target.subject for r in complete.checks] == ["seat-0", "seat-1"]


@pytest.mark.anyio
async def test_two_fresh_counter_failures_close_a_reproduction_question(local):
    agent, host = local
    host.feature = Feature.model_validate(snapshot(available=True))
    host.reproduce = True
    task = await agent.inspect("tickets")
    pins = PINS | {"b": "r4"}
    initial = plan(task, pins)
    a, b = initial.next(utc_now()).targets
    first = await observe(agent, host, task, initial, (a,))

    async def probe(audit, question):
        host.audit = audit
        result = (await agent.execute(audit.run, task, observe=(b,), pins=pins)).result
        assert result.outcomes[0].reason == "CONFIRMED_MISMATCH"
        return collect(audit, task, result, oracle=host.oracle, verify=host.verify, now=utc_now(), question=question)

    original = await probe(first, "Does the first preview reflect a release?")
    question = "Does a fresh lease reproduce the defect?"
    flow = Workflow(audit=original, budget=4, independent=True).discover(b, question, utc_now())
    (ref,) = flow.bases(b, utc_now())
    flow, _ = flow.propose(Proposal(stage="explore", check=b, ref=ref), utc_now())
    repeated = await probe(flow.audit, question)
    report = flow.update(repeated, utc_now()).report(utc_now())
    assert report.verdict == "FAIL" and not report.questions
    assert report.checks[1].evidence == original.facts[1]
    assert [len(f.refs) for f in report.history] == [1, 2, 2]
    assert {digest(r.payload()) for r in host.store.records()} == {ref for f in report.history for ref in f.refs}


@pytest.mark.anyio
async def test_moving_a_factor_from_fixture_to_input_reopens_only_its_check(local):
    agent, host = local
    data = snapshot(available=True)
    host.feature = Feature.model_validate(data)
    task = await agent.inspect("tickets")
    pins = PINS | {"b": "r4"}
    host.audit = plan(task, pins)
    a, b = host.audit.next(utc_now()).targets
    result = (await agent.execute("trial", task, pins=pins)).result
    now = utc_now()
    captured = collect(host.audit, task, result, oracle=host.oracle, verify=host.verify, now=now)
    complete = captured.skip_exploration("All approved counters were checked.", now)

    async def approve(screen):
        return Review(snapshot=digest(screen), decision="approve")

    flow = await Workflow(audit=complete, budget=4, independent=True).review(approve)
    assert flow.report(now).verdict == "PASS"
    data["objectives"][1]["factors"][0]["location"] = "input"
    host.feature = Feature.model_validate(data)
    with pytest.raises(RuntimeFailure) as error:
        await agent.execute("trial", task, observe=(b,), pins=pins)
    assert error.value.code == "SOURCE_MOVED"
    fresh = await agent.inspect("tickets")
    assert fresh.stamp != task.stamp
    with pytest.raises(RuntimeFailure) as error:
        await agent.execute("trial", replace(task, feature=fresh.feature, design=fresh.design), observe=(b,), pins=pins)
    assert error.value.code == "PREPARED_TASK_CHANGED"
    revised = complete.revised(plan(fresh, pins))
    assert revised.scope(a) == complete.scope(a) and revised.scope(b) != complete.scope(b)
    updated = flow.update(revised, now)
    assert updated.approved is None and updated.report(now).verdict == "INCONCLUSIVE"
    assert updated.next(now).targets == (b,) and revised.retired == complete.facts[1].refs
    assert revised.revised(host.audit).next(now).targets == (b,)
    with pytest.raises(RuntimeFailure):
        revised.record(complete.facts[1])
    with pytest.raises(RuntimeFailure):
        collect(revised, task, result, oracle=host.oracle, verify=host.verify, now=now)
    forged = result.model_copy(update={"design": fresh.design.ref, "outcomes": result.outcomes[1:]})
    blocked = collect(revised, fresh, forged, oracle=host.oracle, verify=host.verify, now=now)
    assert Gap(reason="UNVERIFIED_EVIDENCE", ref=b) in blocked.gaps and blocked.facts == complete.facts
    assert len(host.store.records()) == 2


@pytest.mark.anyio
async def test_extra_levels_do_not_change_the_scope_of_an_existing_vector(local):
    agent, host = local
    data = snapshot(available=True)
    host.feature = Feature.model_validate(data)
    pins = PINS | {"b": "r4"}
    before = plan(await agent.inspect("tickets"), pins)
    data["objectives"][1]["factors"][0]["levels"] = (1, 2)
    host.feature = Feature.model_validate(data)
    after = plan(await agent.inspect("tickets"), pins)
    assert len(after.targets) == 3
    assert all(before.scope(t.check) == after.scope(t.check) for t in before.targets)


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["text", "revision", "remove-pins", "remove-source", "unavailable"])
async def test_implicit_scope_tracks_the_full_snapshot_and_cannot_reuse_a_narrower_approval(local, change):
    agent, host = local
    data = snapshot(available=True)
    if change != "remove-pins":
        del data["objectives"][1]["source_pins"]
    host.feature = Feature.model_validate(data)
    task = await agent.inspect("tickets")
    pins = PINS | {"b": "r4"}
    initial = plan(task, pins)
    a, b = initial.next(utc_now()).targets
    captured = await observe(agent, host, task, initial, (a,))
    captured = await observe(agent, host, task, captured, (b,))
    passed = captured.skip_exploration("Reviewed all counters.", utc_now())
    assert passed.report(utc_now()).verdict == "PASS"
    if change == "text":
        data["sources"][-1]["excerpt"] = "Hold additional seats."
    elif change == "revision":
        data["sources"][-1]["revision"] = pins["b"] = "r5"
    elif change == "remove-pins":
        del data["objectives"][1]["source_pins"]
    elif change == "remove-source":
        data["sources"] = data["sources"][:-1]
        pins = PINS
    else:
        data["sources"][-1].update(unavailable="offline", excerpt="")
        pins = PINS
    host.feature = Feature.model_validate(data)
    fresh = await agent.inspect("tickets")
    revised = passed.revised(plan(fresh, pins))
    assert revised.scope(a) == passed.scope(a)
    assert revised.retired == captured.facts[1].refs
    assert revised.report(utc_now()).verdict == "INCONCLUSIVE"
    if change == "remove-source":
        assert revised.next(utc_now()).stage == "sources"
    elif change == "unavailable":
        assert revised.next(utc_now()).stage != "execute"
    else:
        assert revised.next(utc_now()).targets == (b,)
    with pytest.raises(RuntimeFailure):
        revised.skip_exploration("No further counters.", utc_now())
    assert len(host.store.records()) == 2


@pytest.mark.anyio
async def test_unassigned_check_in_a_mixed_plan_needs_every_confirmation_after_recovery(local):
    agent, host = local
    data = snapshot()
    del data["objectives"][1]["source_pins"]
    host.feature = Feature.model_validate(data)
    task = await agent.inspect("tickets")
    audit = plan(task)
    a, b = (case.name for case in task.design.proposal.cases)
    checked = await observe(agent, host, task, audit, (a,))
    data["sources"] = snapshot(available=True)["sources"]
    host.feature = Feature.model_validate(data)
    fresh = await agent.inspect("tickets")
    for pins in (None, PINS, PINS | {"b": "r5"}):
        assert plan(fresh, pins or {}).next(utc_now()).stage == "sources"
        with pytest.raises(RuntimeFailure) as error:
            await agent.execute("trial", fresh, observe=(b,), pins=pins)
        assert error.value.code == "UNVERIFIED_SOURCE"
    recovered = checked.revised(plan(fresh, PINS | {"b": "r4"}))
    assert recovered.next(utc_now()).targets == (b,)
    done = await observe(agent, host, fresh, recovered, (b,))
    assert done.facts[0] == checked.facts[0] and len(host.store.records()) == 2


@pytest.mark.anyio
async def test_whitespace_is_not_a_restored_contract_even_with_a_matching_pin(local):
    agent, host = local
    data = snapshot(available=True)
    del data["objectives"][1]["source_pins"]
    data["sources"][-1]["excerpt"] = "   "
    host.feature = Feature.model_validate(data)
    task = await agent.inspect("tickets")
    pins = PINS | {"b": "r4"}
    host.audit = plan(task, pins)
    assert host.audit.next(utc_now()).stage == "sources"
    with pytest.raises(RuntimeFailure):
        await agent.execute("trial", task, pins=pins, observe=(task.design.proposal.cases[1].name,))
    assert not host.store.records()


@pytest.mark.anyio
@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("reload", [False, True])
async def test_selected_turn_and_workflow_issue_one_identical_synthetic_read(local, index, reload):
    agent, host = local
    host.feature = Feature.model_validate(snapshot(available=True))
    task = await agent.inspect("tickets")
    audit = plan(task, PINS | {"b": "r4"})
    checks = audit.next(utc_now()).targets
    assert len(checks) == 2
    choice = Proposal(stage="execute", check=checks[index])
    flow, expected = Workflow(audit=audit, budget=3).propose(choice, utc_now())
    work = Work(sources_ready=True, criteria_ready=True, design_ready=True, required=checks)
    state = project((), revision=audit.revision, budget=3, work=work)
    turn = state.advance((choice,))
    step = turn.next
    if reload:
        flow = Workflow.model_validate_json(flow.model_dump_json())
        journal = [StageEvent.model_validate_json(e.model_dump_json()) for e in turn.events]
        step = project(journal, revision=audit.revision, budget=3, work=work).next()
    assert step.targets == flow.next(utc_now()).targets == expected.targets == (checks[index],)
    updated = await observe(agent, host, task, audit, step.targets)
    assert len(updated.facts) == len(host.store.records()) == 1
    assert updated.facts[0].check == checks[index]
    continued = flow.update(updated, utc_now())
    assert Workflow.model_validate_json(continued.model_dump_json()).next(utc_now()).targets == (checks[1 - index],)


@pytest.mark.anyio
@pytest.mark.parametrize("revisit", [False, True])
async def test_selected_execution_expires_when_its_own_receipt_arrives(local, revisit):
    agent, host = local
    host.feature = Feature.model_validate(snapshot(available=True))
    task = await agent.inspect("tickets")
    audit = plan(task, PINS | {"b": "r4"})
    a, b = audit.next(utc_now()).targets
    work = Work(turn=2, sources_ready=True, criteria_ready=True, design_ready=True, required=(a, b))
    journal = []

    def replay():
        saved = (type(e).model_validate_json(e.model_dump_json()) for e in journal)
        return project(saved, revision=audit.revision, budget=3, work=work)

    if revisit:
        journal.append(replay().start())
        journal.append(
            Observation(kind="fact", ref="detail", check=a, revision=audit.revision, order=2, turn=2, eligible=True)
        )
    first = (
        Proposal(stage="execute", check=a, action="revisit", ref="detail")
        if revisit
        else Proposal(stage="execute", check=a)
    )
    state = replay()
    turn = state.advance((first,))
    journal.extend(turn.events)
    assert replay().next().targets == turn.next.targets == (a,)
    observed = await observe(agent, host, task, audit, turn.next.targets)
    assert len(host.store.records()) == 1
    work = work.model_copy(update={"turn": 3})
    journal.append(
        Observation(
            kind="fact",
            role="verification",
            ref=observed.facts[0].refs[0],
            check=a,
            revision=audit.revision,
            order=len(journal) + 1,
            turn=3,
            eligible=True,
        )
    )
    resumed = replay()
    assert resumed.next().targets == (b,)
    refused = resumed.advance((Proposal(stage="execute", check=a),))
    assert not refused.accepted and not refused.next.targets
    second = resumed.advance((Proposal(stage="execute", check=b),))
    assert second.next.targets == (b,)
    done = await observe(agent, host, task, observed, second.next.targets)
    assert [row.check for row in done.facts] == [a, b]
    assert len(host.store.records()) == 2


@pytest.mark.anyio
async def test_delayed_receipt_only_satisfies_the_accepted_reread(local):
    agent, host = local
    host.feature = Feature.model_validate(snapshot(available=True))
    task = await agent.inspect("tickets")
    audit = plan(task, PINS | {"b": "r4"})
    start, first, observed, second, end = [f"2026-03-16T00:00:{s}Z" for s in (10, 15, 16, 17, 25)]
    a, b = audit.next(start).targets

    async def read(flow, step):
        host.audit = flow.audit
        return (await agent.execute(flow.audit.run, task, observe=step.targets, pins=dict(flow.audit.pins))).result

    def apply(flow, result, at, now):
        def verify(scope, reading):
            assert host.verify(scope, reading)
            return at, end

        recorded = collect(flow.audit, task, result, oracle=host.oracle, verify=verify, now=now)
        return flow.update(recorded, now)

    flow = Workflow(audit=audit, budget=10)
    for check in (a, b):
        flow, step = flow.propose(Proposal(stage="execute", check=check), start)
        flow = apply(flow, await read(flow, step), start, start)
    basis = Basis(kind="fact", ref="one", check=a, revision=audit.revision, order=3, eligible=True)
    requested, step = flow.context(basis).propose(Proposal(stage="execute", check=a, ref="one"), first)
    late = await read(requested, step)
    waiting = requested.context(basis.model_copy(update={"order": 4, "ref": "two"}))
    restored = Workflow.model_validate_json(waiting.model_dump_json())
    repeat = Proposal(stage="execute", check=a, ref="two")
    with pytest.raises(RuntimeFailure) as error:
        restored.propose(repeat, second)
    assert error.value.code == "RECHECK_PENDING" and len(host.store.records()) == 3
    assert restored.bases(a, second, stage="execute") == ("two",)
    answered = apply(restored, late, observed, second)
    renewed, _ = answered.propose(repeat, second)
    resumed = Workflow.model_validate_json(renewed.model_dump_json())
    assert resumed.next(second).targets == (a,)
    assert apply(resumed, late, observed, second).report(second).verdict == "INCONCLUSIVE"
    with pytest.raises(RuntimeFailure):
        resumed.audit.skip_exploration("No further reader.", second)
