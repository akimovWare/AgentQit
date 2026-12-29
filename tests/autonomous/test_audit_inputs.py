"""Use the public agents, journal and executor rather than prerecorded run summaries."""

from dataclasses import replace
from pathlib import Path
from runpy import run_path

import pytest

from qa_autonomous.adapters.local import Observatory, Rehearsal, make_plan, read_brief
from qa_autonomous.adapters.sqlite import SQLiteStore
from qa_autonomous.core.engine import Runner, new_run
from qa_autonomous.core.plan import Check, Plan
from qa_autonomous.core.state import Assessment, Observation, Scope, after
from qa_autonomous.feature.agent import FeatureAgent
from qa_autonomous.feature.audit import Report
from qa_autonomous.feature.audit_inputs import collect, from_feature, from_run
from qa_autonomous.feature.catalog import Inventory
from qa_autonomous.feature.design import TableDesigner
from qa_autonomous.feature.fixtures import Transition
from qa_autonomous.feature.runner import Executor
from qa_autonomous.sdk.design import Gap, Source, Value
from qa_autonomous.sdk.messages import digest, utc_now
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import EvidenceScope, RunStore

EXAMPLE = run_path(str(Path(__file__).parents[2] / "examples/autonomous/feature_cycle.py"))


@pytest.mark.anyio
async def test_cycle_follows_actual_decisions_preserves_earlier_evidence_and_confirms_a_defect(tmp_path):
    report = await EXAMPLE["run"](tmp_path)
    steps = report.steps
    assert [s.stage for s in steps] == [
        "sources",
        "criteria",
        "design",
        "execute",
        "explore",
        "audit",
        "design",
        "execute",
        "audit",
        "report",
    ]
    good, failed = report.checks
    assert steps[6].targets == steps[7].targets == (failed.target.check,)
    assert good.verdict == "PASS" and failed.verdict == report.verdict == "FAIL"
    assert len(failed.evidence.refs) == 2 and "2/2 mandatory checked" in report.text()
    assert [e.verdict for e in report.history] == ["PASS", "PASS", "INCONCLUSIVE", "FAIL"]
    assert report.history[1].scope == report.history[2].scope != failed.evidence.scope
    assert good.evidence == report.history[0]
    assert Report.model_validate_json(report.model_dump_json()).text() == report.text()
    journal = RunStore(tmp_path)
    journal.manifest()
    assert {digest(row.payload()) for row in journal.records()} == {r for e in report.history for r in e.refs}


@pytest.mark.anyio
@pytest.mark.parametrize("budget", [0, 3, 4, 6, 7])
async def test_snapshot_without_model_at_each_interruption(tmp_path, budget):
    report = await EXAMPLE["run"](tmp_path, budget=budget)
    steps = report.steps
    assert len(steps) == budget
    assert report.verdict == "INCONCLUSIVE" and report.stop == "BUDGET_EXHAUSTED"
    assert "BUDGET_EXHAUSTED" in report.text()
    if budget == 6:
        assert report.next.stage == "design" and len(report.next.targets) == 1
        assert report.checks[0].verdict == "PASS" and report.checks[1].verdict == "INCONCLUSIVE"


@pytest.fixture
async def feature_task(tmp_path):
    journal = RunStore(tmp_path)
    journal.initialize(
        EvidenceScope(product="tests", profile="offline", profile_digest=digest(1), registry_digest=digest(2))
    )
    host = EXAMPLE["Counter"](journal)
    agent = FeatureAgent(host.snapshot, TableDesigner(), host.inventory, host.execution)
    task = await agent.inspect("tickets")
    cases = task.design.proposal.cases
    host.audit = from_feature(
        task,
        run="trial",
        build=EXAMPLE["BUILD"],
        pins=EXAMPLE["PINS"],
        subjects={c.name: f"seat-{i}" for i, c in enumerate(cases)},
    )
    return agent, host, task


@pytest.mark.anyio
async def test_verified_journal_cannot_be_substituted_or_redated(feature_task):
    agent, host, task = feature_task
    audit = host.audit
    result = (await agent.execute(audit.run, task)).result
    now = utc_now()
    captured = collect(audit, task, result, oracle=host.oracle, verify=host.verify, now=now)
    assert captured.next(now).stage == "explore"
    assert (
        collect(captured, task, result, oracle=host.oracle, verify=host.verify, now=now, question="Again?") == captured
    )
    for changes in ({"build": "other"}, {"run": "other"}, {"design": digest("another")}):
        with pytest.raises(RuntimeFailure):
            collect(audit, task, result.model_copy(update=changes), oracle=host.oracle, verify=host.verify, now=now)
    row = result.outcomes[0]
    for changes in ({"vector": digest("other")}, {"definition": digest("old")}, {"subject": "wrong"}):
        reading = row.readings[0].model_copy(update=changes)
        tampered = result.model_copy(update={"outcomes": (row.model_copy(update={"readings": (reading,)}),)})
        with pytest.raises(RuntimeFailure):
            collect(audit, task, tampered, oracle=host.oracle, verify=host.verify, now=now)
    for verify in (lambda *_: None, lambda *_: (after(now, 1), after(now, 2))):
        assert (
            collect(audit, task, result, oracle=host.oracle, verify=verify, now=now).report(now).verdict
            == "INCONCLUSIVE"
        )
    for changes in ({"readings": ()}, {"expected": 0}, {"expected": None}, {"verdict": "FAIL"}):
        forged = result.model_copy(update={"outcomes": (row.model_copy(update=changes), result.outcomes[1])})
        report = collect(audit, task, forged, oracle=host.oracle, verify=host.verify, now=now).report(now)
        assert report.checks[0].verdict == "INCONCLUSIVE"


@pytest.mark.anyio
async def test_partial_observation_uses_only_bound_cases_and_never_prepares_writes(feature_task):
    agent, host, task = feature_task
    first, second = task.design.proposal.cases
    inventory = Inventory(task.inventory.available[:1], (), (Gap(reason="unknown_capability", ref="released"),))

    async def partial(design):
        return inventory

    agent = replace(agent, inventory=partial)
    task = await agent.inspect("tickets")
    assert not (await agent.execute("trial", task)).result
    audit = from_feature(
        task,
        run="trial",
        build=EXAMPLE["BUILD"],
        pins=EXAMPLE["PINS"],
        subjects={first.name: "seat-0", second.name: "seat-1"},
    )
    step = audit.next(utc_now())
    assert step.stage == "execute" and step.targets == (first.name,)
    observed = await agent.execute("trial", task, observe=step.targets)
    partial = collect(audit, task, observed.result, oracle=host.oracle, verify=host.verify, now=utc_now())
    assert partial.report(utc_now()).checks[0].verdict == "PASS"
    assert partial.report(utc_now()).verdict == "INCONCLUSIVE"
    assert observed.result.verdict == "INCONCLUSIVE"
    assert observed.result.outcomes[0].verdict == "PASS"
    for selection in ((), ("unknown",), (second.name,), (first.name, first.name)):
        with pytest.raises(RuntimeFailure):
            await agent.execute("trial", task, observe=selection)

    async def unavailable(lease):
        return host.state.model_copy(update={"facts": (Value(name="seats", value=1),)})

    host.current = unavailable
    move = Transition(capability="empty", delta=(Value(name="seats", value=-1),), max_units=1)
    executor = Executor(host, inventory, "local", transitions=(move,))
    result = await executor.run("trial", task.feature, task.design, observe=(first.name,))
    assert result.outcomes[0].reason == "NO_PREPARATION_PATH"


@pytest.mark.anyio
async def test_reaudit_saved_run_without_model_or_freshness_reset(tmp_path):
    plan = make_plan(read_brief("demo"), "pass")
    store = SQLiteStore(tmp_path / "runs.db")
    run = await store.create(
        new_run(
            plan=plan,
            owner="local",
            request_id="sample",
            profile="demo",
            provider="rehearsal",
            provider_hash=digest("host"),
            now=utc_now(),
        )
    )
    job = Runner(store, Observatory(plan), Rehearsal(), run.provider_hash)
    await job.drive(run)
    saved = await store.load(run.run_id, run.owner)
    await store.aclose()
    sources = (Source(ref=plan.source, kind="requirement", revision=plan.revision, excerpt=plan.goal),)
    now = utc_now()
    assert from_run(saved, sources=()).next(now).stage == "sources"
    audit = from_run(saved, sources=sources).skip_exploration("Offline scope is exhausted", now)
    assert audit.report(now).verdict == "PASS"
    assert audit.report(after(now, 601)).verdict == "INCONCLUSIVE"
    key = plan.checks[0].check_id
    original = saved.records[key]
    for data in ({}, {"value": None}, {"value": ["  ", {}]}):
        empty = original.observation.model_copy(update={"data": data})
        saved.records[key] = original.model_copy(update={"observation": empty, "checksum": digest(empty)})
        assert from_run(saved, sources=sources).review(now).targets == (key,)
    saved.records[key] = original.model_copy(update={"checksum": digest("tampered")})
    with pytest.raises(RuntimeFailure):
        from_run(saved, sources=sources)


@pytest.mark.anyio
async def test_missing_pins_subjects_and_changed_design_fail_closed(feature_task):
    agent, host, task = feature_task
    audit = host.audit
    options = dict(run=audit.run, build=audit.build, subjects={}, pins={"rule": "r3"})
    missing = from_feature(task, **options)
    assert missing.next(utc_now()).stage == "sources"
    assert {g.reason for g in missing.gaps} == {"unverified_source", "unbound_target"}
    with pytest.raises(RuntimeFailure):
        from_feature(replace(task, feature=task.feature.model_copy(update={"revision": "new"})), **options)
    result = (await agent.execute(audit.run, task)).result
    with pytest.raises(RuntimeFailure):
        collect(
            audit.model_copy(update={"revision": "other"}),
            task,
            result,
            oracle=host.oracle,
            verify=host.verify,
            now=utc_now(),
        )
    with pytest.raises(RuntimeFailure):
        collect(missing, task, result, oracle=host.oracle, verify=host.verify, now=utc_now())


def _dependent(check, parent):
    return check.model_copy(update={"prerequisites": (parent.check_id,)})


@pytest.mark.anyio
async def test_saved_dependency_requires_fresh_correlated_records(tmp_path):
    plan = make_plan(read_brief("demo"), "pass")
    first, second = plan.checks
    plan = plan.model_copy(
        update={
            "checks": (
                first.model_copy(update={"precondition": True}),
                _dependent(second, first),
            )
        }
    )
    sources = (Source(ref=plan.source, kind="contract", revision=plan.revision, excerpt=plan.goal),)
    store = SQLiteStore(tmp_path / "dependent.db")
    run = await store.create(
        new_run(
            plan=plan,
            owner="local",
            request_id="sample",
            profile="demo",
            provider="rehearsal",
            provider_hash=digest("host"),
            now=utc_now(),
        )
    )
    job = Runner(store, Observatory(plan), Rehearsal(), run.provider_hash)
    saved = await job.drive(run)
    await store.aclose()
    check = saved.records[second.check_id]
    dependency = saved.records[first.check_id]
    later = dependency.observation.model_copy(update={"observed_at": after(check.observation.observed_at, 2)})
    shifted = dependency.model_copy(update={"observation": later, "checksum": digest(later)})
    saved.records[first.check_id] = shifted
    saved.records[second.check_id] = check.model_copy(update={"refs": (shifted.ref,)})
    rolled_back = from_run(saved, sources=sources)
    assert rolled_back.report(later.observed_at).verdict == "INCONCLUSIVE"
    saved.records.pop(first.check_id)
    saved.records[second.check_id] = check
    assert from_run(saved, sources=sources).gaps[0].reason == "UNMET_DEPENDENCY"
    saved.records[first.check_id] = dependency
    saved.records[second.check_id] = check.model_copy(update={"refs": ()})
    with pytest.raises(RuntimeFailure):
        from_run(saved, sources=sources)
    expired = dependency.observation.valid_until
    late = check.observation.model_copy(update={"observed_at": expired, "valid_until": after(expired, 1)})
    saved.records[second.check_id] = check.model_copy(update={"observation": late, "checksum": digest(late)})
    assert from_run(saved, sources=sources).gaps[0].reason == "STALE_PRECONDITION"
    saved.records[second.check_id] = check
    saved.reason = "BUDGET_EXHAUSTED"
    assert from_run(saved, sources=sources).gaps[0].reason == saved.reason
    saved.plan = plan.model_copy(update={"checks": (first, second.model_copy(update={"criterion": first.criterion}))})
    with pytest.raises(RuntimeFailure) as exc:
        from_run(saved, sources=sources)
    assert exc.value.code == "CORRUPT_EVIDENCE"


@pytest.mark.anyio
async def test_feature_key_change_cannot_reuse_a_pass_or_exploration(feature_task):
    agent, host, task = feature_task
    audit = host.audit
    result = (await agent.execute(audit.run, task)).result
    now = utc_now()
    done = collect(audit, task, result, oracle=host.oracle, verify=host.verify, now=now).skip_exploration(
        "Original task only", now
    )
    assert done.report(now).verdict == "PASS"

    async def other_snapshot(key):
        return task.feature.model_copy(update={"key": key})

    other = await replace(agent, snapshot=other_snapshot).inspect("other")
    plan = from_feature(
        other,
        run=audit.run,
        build=audit.build,
        pins=dict(audit.pins),
        subjects={t.check: t.subject for t in audit.targets},
    )
    revised = done.revised(plan)
    assert revised.report(now).verdict == "INCONCLUSIVE"
    assert revised.next(now).stage == "execute"
    assert revised.exploration is None
    assert all(done.scope(t.check) != revised.scope(t.check) for t in plan.targets)
    with pytest.raises(RuntimeFailure):
        collect(plan, task, result, oracle=host.oracle, verify=host.verify, now=now)


@pytest.mark.anyio
@pytest.mark.parametrize("mandatory", [True, False])
async def test_partial_run_still_owes_its_independent_mandatory_precondition(tmp_path, mandatory):
    plan = make_plan(read_brief("demo"), "pass")
    assertion, setup = plan.checks
    plan = plan.model_copy(
        update={"checks": (assertion, setup.model_copy(update={"precondition": True, "mandatory": mandatory}))}
    )
    sources = (Source(ref=plan.source, kind="requirement", revision=plan.revision, excerpt=plan.goal),)
    store = SQLiteStore(tmp_path / "partial.db")
    run = await store.create(
        new_run(
            plan=plan,
            owner="local",
            request_id="partial",
            profile="demo",
            provider="rehearsal",
            provider_hash=digest("host"),
            now=utc_now(),
        )
    )

    async def drive(current):
        return await Runner(store, Observatory(plan), Rehearsal(), current.provider_hash).drive(current, steps=1)

    partial = await drive(run)
    assert list(partial.records) == [assertion.check_id] and not partial.gaps
    audit = from_run(partial, sources=sources)
    if mandatory:
        assert audit.report(utc_now()).verdict == "INCONCLUSIVE"
        assert audit.next(utc_now()).targets == (setup.check_id,)
    else:
        assert audit.report(utc_now()).verdict == "PASS"
    complete = await drive(partial)
    await store.aclose()
    assert (
        from_run(complete, sources=sources).skip_exploration("Fixed offline scope", utc_now()).report(utc_now()).verdict
        == "PASS"
    )


@pytest.mark.anyio
async def test_new_change_revision_retires_old_results(feature_task):
    agent, host, task = feature_task
    audit = host.audit
    result = (await agent.execute(audit.run, task)).result
    now = utc_now()
    done = collect(audit, task, result, oracle=host.oracle, verify=host.verify, now=now).skip_exploration(
        "Reviewed original change", now
    )
    rule, change = task.feature.sources

    async def snapshot(key):
        return task.feature.model_copy(update={"sources": (rule, change.model_copy(update={"revision": "new"}))})

    updated = await replace(agent, snapshot=snapshot).inspect(task.feature.key)
    plan = from_feature(
        updated,
        run=audit.run,
        build=audit.build,
        pins=dict(audit.pins) | {"change": "new"},
        subjects={t.check: t.subject for t in audit.targets},
    )
    revised = done.revised(plan)
    assert revised.report(now).verdict == "INCONCLUSIVE"
    with pytest.raises(RuntimeFailure):
        revised.skip_exploration("Independent review", now)
    assert revised.next(now).stage == "execute"
    assert revised.facts == done.facts and all(row.evidence is None for row in revised.report(now).checks)


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["pass", "defect"])
async def test_next_check_needs_a_current_passing_prerequisite(tmp_path, case):
    plan = make_plan(read_brief("demo"), case)
    first, second = plan.checks
    plan = plan.model_copy(
        update={
            "checks": (
                _dependent(second, first),
                first.model_copy(update={"mandatory": False}),
            )
        }
    )
    sources = (Source(ref=plan.source, kind="requirement", revision=plan.revision, excerpt=plan.goal),)
    store = SQLiteStore(tmp_path / "follow.db")
    run = await store.create(
        new_run(
            plan=plan,
            owner="local",
            request_id="sample",
            profile="demo",
            provider="rehearsal",
            provider_hash=digest("host"),
            now=utc_now(),
        )
    )
    before = from_run(run, sources=sources)
    partial = await Runner(store, Observatory(plan), Rehearsal(), run.provider_hash).drive(run, steps=1)
    await store.aclose()
    audit = from_run(partial, sources=sources)
    now = utc_now()
    if case == "defect":
        assert audit.next(now).stage != "execute"
        # An optional failed prerequisite blocks the mandatory assertion.
        partial.finish(now)
        assert audit.report(now).verdict == partial.snapshot["verdict"] == "INCONCLUSIVE"
        assert audit.report(now).checks[1].verdict == "FAIL"
    else:
        assert audit.next(now).targets == (second.check_id,)
        assert audit.next(after(now, 601)).stage != "execute"
    assert before.next(now).targets == (first.check_id,)


@pytest.mark.anyio
async def test_an_outcome_cannot_supply_its_own_oracle(feature_task):
    agent, host, task = feature_task
    host.reproduce = True
    task = await agent.inspect(task.feature.key)
    audit = host.audit = from_feature(
        task,
        run="trial",
        build=EXAMPLE["BUILD"],
        pins=EXAMPLE["PINS"],
        subjects={t.check: t.subject for t in host.audit.targets},
    )
    result = (await agent.execute(audit.run, task)).result
    good, bad = result.outcomes
    assert bad.verdict == "FAIL" and [r.value for r in bad.readings] == [False, False]
    forged = bad.model_copy(update={"expected": False, "verdict": "PASS", "reason": "OBSERVED"})
    amended = result.model_copy(update={"verdict": "PASS", "outcomes": (good, forged)})
    report = collect(audit, task, amended, oracle=host.oracle, verify=host.verify, now=utc_now()).report(utc_now())
    assert report.verdict == "INCONCLUSIVE"
    assert report.checks[0].verdict == "PASS" and report.checks[1].reason == "ORACLE_MISMATCH"
    assert report.checks[1].evidence.expected == "True"


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["ready", "verify"])
async def test_cycle_reports_host_failures_without_exception_details(tmp_path, monkeypatch, failure):
    def unavailable(*args):
        raise OSError("private diagnostic")

    async def refused(*args):
        unavailable()

    monkeypatch.setattr(EXAMPLE["Counter"], failure, refused if failure == "ready" else unavailable)
    report = await EXAMPLE["run"](tmp_path)
    assert report.stop and report.verdict == "INCONCLUSIVE"
    assert report.next.stage == "design"
    assert "private diagnostic" not in report.model_dump_json()


def switch_run(actual, *, precondition=False, optional_off=False):
    now = "2026-03-16T00:00:00Z"
    checks = tuple(
        Check(
            check_id=key,
            criterion="switch",
            requirement="power",
            expectation=expected,
            subject=f"lamp-{key}",
            rule=f"rule-{key}",
            operation="lamp.read",
            risk="Incorrect state",
            technique="partition",
            precondition=precondition and key == "on",
            mandatory=not (optional_off and key == "off"),
        )
        for key, expected in (("on", "lit"), ("off", "dark"))
    )
    plan = Plan(
        goal="Check both switch positions",
        project="lights",
        source="policy",
        revision="v1",
        build="b1",
        catalog="c1",
        policy="local",
        environment="local",
        checks=checks,
    )
    run = new_run(
        plan=plan,
        owner="local",
        request_id="switch",
        profile="demo",
        provider="rehearsal",
        provider_hash=digest("host"),
        now=now,
    )
    for check, value in zip(checks, actual, strict=False):
        key = check.check_id
        run.pending = Scope(
            run_id=run.run_id,
            attempt_id=key,
            call_id=key,
            plan_ref=plan.ref,
            check_id=key,
            subject=check.subject,
            operation=check.operation,
            build=plan.build,
            catalog=plan.catalog,
            started_at=now,
        )
        run.pending_phase = "read"
        observed = Observation(
            **run.pending.model_dump(),
            session_id="test",
            operation_run_id=key,
            evidence_attempt_id=key,
            observed_at=now,
            valid_until=after(now, 60),
            complete=True,
            http_status=200,
            data={"light": value},
        )
        assessment = Assessment(
            verdict="PASS" if value == check.expectation else "FAIL",
            expected=check.expectation,
            actual=value,
            reason="Checked lamp state",
        )
        run.accept(check, observed, assessment, now)
        run.clear_pending()
    return run


@pytest.mark.parametrize(
    ("actual", "precondition", "verdict"),
    [
        ((), False, "INCONCLUSIVE"),
        (("lit",), False, "INCONCLUSIVE"),
        (("lit", "dark"), False, "PASS"),
        (("dark", "dark"), False, "FAIL"),
        (("dark",), False, "FAIL"),
        (("lit", "lit"), False, "FAIL"),
        (("dark", "dark"), True, "INCONCLUSIVE"),
    ],
)
def test_one_criterion_keeps_both_expectations_and_matches_run_finish(actual, precondition, verdict):
    run = switch_run(actual, precondition=precondition)
    sources = (Source(ref="policy", kind="requirement", revision="v1", excerpt="The lamp follows the switch."),)
    audit = from_run(run, sources=sources)
    report = audit.report(run.created_at)
    run.finish(run.created_at)
    assert report.verdict == run.snapshot["verdict"] == verdict
    assert [c.name for c in report.criteria] == ["switch"]
    assert [(r.target.check, r.target.expectation) for r in report.checks] == [("on", "lit"), ("off", "dark")]
    lines = report.text().splitlines()
    for key, expected in (("on", "lit"), ("off", "dark")):
        assert any(f"switch / {key} " in line and f"expected={expected}" in line for line in lines)
    assert Report.model_validate_json(report.model_dump_json()) == report
    if verdict == "PASS":
        assert audit.next(run.created_at).stage == "explore"
        assert audit.report(after(run.created_at, 60)).verdict == "INCONCLUSIVE"


def test_shared_criterion_never_allows_cross_subject_evidence():
    run = switch_run(("lit", "dark"))
    original = run.records["on"]
    swapped = original.observation.model_copy(update={"subject": "lamp-off"})
    run.records["on"] = original.model_copy(update={"observation": swapped, "checksum": digest(swapped)})
    sources = (Source(ref="policy", kind="contract", revision="v1", excerpt="The lamp follows the switch."),)
    with pytest.raises(RuntimeFailure) as exc:
        from_run(run, sources=sources)
    assert exc.value.code == "CORRUPT_EVIDENCE"


@pytest.mark.parametrize("actual", [("lit",), ("lit", "lit")])
def test_optional_check_preserves_its_expectation_without_overriding_mandatory_result(actual):
    run = switch_run(actual, optional_off=True)
    run.finish(run.created_at)
    sources = (Source(ref="policy", kind="requirement", revision="v1", excerpt="The lamp follows the switch."),)
    report = from_run(run, sources=sources).report(run.created_at)
    assert report.verdict == run.snapshot["verdict"] == "PASS"
    assert report.checks[1].target.expectation == "dark"
    assert not report.checks[1].target.mandatory
    assert "1/1 mandatory checked" in report.text()


@pytest.mark.anyio
async def test_partial_cycle_reads_once_and_revisits_only_the_missing_requirement(tmp_path):
    report = await EXAMPLE["run"](tmp_path, partial=True)
    assert [s.stage for s in report.steps] == ["sources", "criteria", "design", "execute", "explore", "audit", "design"]
    checked, adjacent = report.checks
    fact, probe = report.history
    records = RunStore(tmp_path).records()
    assert len(records) == 2 and {r.input["subject"] for r in records} == {"seat-0", "seat-1"}
    assert report.steps[3].targets == (checked.target.check,)
    assert checked.verdict == "PASS" and checked.evidence == fact
    assert adjacent.evidence == probe and probe.check != fact.check
    assert {digest(r.payload()) for r in records} == {*fact.refs, *probe.refs}
    assert probe.refs[0] in report.exploration
    assert report.verdict == "INCONCLUSIVE" and report.stop == "NO_PROGRESS"
    assert report.next.stage == "design" and report.next.targets == ("waitlist",)
    assert report.gaps == (Gap(reason="untested_requirement", ref="waitlist"),)
    assert Report.model_validate_json(report.model_dump_json()) == report


@pytest.mark.anyio
@pytest.mark.parametrize("question", [False, True])
async def test_selected_read_with_an_unfinished_table_keeps_all_outstanding_work(feature_task, question):
    agent, host, initial = feature_task

    class Partial(TableDesigner):
        async def analyze(self, feature):
            analysis = await super().analyze(feature)
            if question:
                return analysis.model_copy(update={"questions": ("Which other channels display availability?",)})
            return analysis

        async def propose(self, feature, analysis, feedback):
            proposal = await super().propose(feature, analysis, feedback)
            return proposal.model_copy(update={"cases": proposal.cases[:1]})

    agent = replace(agent, designer=Partial())
    task = await agent.inspect(initial.feature.key)
    (first,) = task.design.proposal.cases
    assert (await agent.execute("trial", task)).result is None
    assert not host.store.records()
    audit = host.audit = from_feature(
        task, run="trial", build=EXAMPLE["BUILD"], pins=EXAMPLE["PINS"], subjects={first.name: "seat-0"}
    )
    step = audit.next(utc_now())
    assert step.stage == "execute" and step.targets == (first.name,)
    result = (await agent.execute(audit.run, task, observe=step.targets)).result
    assert result.verdict == "INCONCLUSIVE" and result.outcomes[0].verdict == "PASS"
    assert len(host.store.records()) == 1 and not result.outcomes[0].receipts
    now = utc_now()
    captured = collect(audit, task, result, oracle=host.oracle, verify=host.verify, now=now)
    assert len(captured.facts) == 1 and captured.next(now).stage == "explore"
    assert collect(captured, task, result, oracle=host.oracle, verify=host.verify, now=now) == captured
    with pytest.raises(RuntimeFailure):
        captured.skip_exploration("No additional risk", now)
    stopped = captured.report(now, stop="NEEDS_DECISION")
    assert stopped.next.stage == ("criteria" if question else "design")
    assert stopped.verdict == "INCONCLUSIVE" and stopped.exploration is None
    assert bool(stopped.questions) == question and any(g.reason == "missing_vector" for g in stopped.gaps)
    refused = collect(audit, task, result, oracle=host.oracle, verify=lambda *_: None, now=now)
    assert not refused.facts and refused.report(now).checks[0].verdict == "INCONCLUSIVE"
    with pytest.raises(RuntimeFailure):
        collect(
            audit,
            task,
            result.model_copy(update={"outcomes": result.outcomes * 2}),
            oracle=host.oracle,
            verify=host.verify,
            now=now,
        )


@pytest.mark.anyio
@pytest.mark.parametrize("issue", ["missing-source", "duplicate", "bad-vector", "wrong-source"])
async def test_partial_read_cannot_bypass_design_validation(feature_task, issue):
    agent, host, original = feature_task
    feature = original.feature
    if issue == "missing-source":
        feature = feature.model_copy(update={"incomplete": True})

    async def snapshot(key):
        return feature

    class Invalid(TableDesigner):
        async def propose(self, feature, analysis, feedback):
            proposal = await super().propose(feature, analysis, feedback)
            first, second = proposal.cases
            if issue == "duplicate":
                second = second.model_copy(update={"name": first.name})
            if issue == "bad-vector":
                first = first.model_copy(update={"vector": first.vector.model_copy(update={"values": ()})})
            if issue == "wrong-source":
                first = first.model_copy(update={"requirement": "other"})
            return proposal.model_copy(update={"cases": (first, second)})

    agent = replace(agent, snapshot=snapshot, designer=Invalid())
    task = await agent.inspect(feature.key)
    selected = (task.design.proposal.cases[0].name,)
    audit = from_feature(
        task, run="trial", build=EXAMPLE["BUILD"], pins=EXAMPLE["PINS"], subjects={selected[0]: "seat-0"}
    )
    assert selected[0] not in audit.next(utc_now()).targets
    with pytest.raises(RuntimeFailure):
        await agent.execute("trial", task, observe=selected)
    with pytest.raises(RuntimeFailure):
        await Executor(host, task.inventory, "local").run("trial", feature, task.design, observe=selected)
    assert not host.store.records()


@pytest.mark.anyio
async def test_bad_binding_is_local_and_never_accepted_as_a_read(feature_task):
    agent, host, initial = feature_task

    class BadBinding(TableDesigner):
        async def propose(self, feature, analysis, feedback):
            proposal = await super().propose(feature, analysis, feedback)
            first, second = proposal.cases
            second = second.model_copy(update={"capabilities": ("unknown",)})
            return proposal.model_copy(update={"cases": (first, second)})

    agent = replace(agent, designer=BadBinding())
    task = await agent.inspect(initial.feature.key)
    good, bad = task.design.proposal.cases
    assert Gap(reason="invalid_binding", ref=bad.name) in task.gaps
    audit = host.audit = from_feature(
        task,
        run="trial",
        build=EXAMPLE["BUILD"],
        pins=EXAMPLE["PINS"],
        subjects={good.name: "seat-0", bad.name: "seat-1"},
    )
    step = audit.next(utc_now())
    assert step.stage == "execute" and step.targets == (good.name,)
    for selection in ((bad.name,), (good.name, bad.name)):
        with pytest.raises(RuntimeFailure):
            await agent.execute(audit.run, task, observe=selection)
        with pytest.raises(RuntimeFailure):
            await Executor(host, task.inventory, "local").run(audit.run, task.feature, task.design, observe=selection)
    assert not host.store.records()
    result = (await agent.execute(audit.run, task, observe=step.targets)).result
    checked = collect(audit, task, result, oracle=host.oracle, verify=host.verify, now=utc_now())
    assert len(host.store.records()) == 1 and checked.facts[0].check == good.name
    assert checked.report(utc_now()).verdict == "INCONCLUSIVE"
    assert checked.next(utc_now()).stage == "explore"


@pytest.mark.anyio
async def test_two_confirmed_mismatches_and_an_independent_pass_forbid_skip(feature_task):
    agent, host, initial = feature_task
    host.reproduce = True
    task = await agent.inspect(initial.feature.key)
    audit = host.audit = from_feature(
        task,
        run="trial",
        build=EXAMPLE["BUILD"],
        pins=EXAMPLE["PINS"],
        subjects={t.check: t.subject for t in host.audit.targets},
    )
    result = (await agent.execute(audit.run, task, observe=audit.next(utc_now()).targets)).result
    now = utc_now()
    captured = collect(audit, task, result, oracle=host.oracle, verify=host.verify, now=now)
    good, bad = captured.facts
    assert good.verdict == "PASS" and bad.verdict == "FAIL" and len(bad.refs) == 2
    assert len(host.store.records()) == 3
    with pytest.raises(RuntimeFailure):
        captured.skip_exploration("No additional risk", now)
    assert captured.report(now, stop="AUDIT_UNAVAILABLE").verdict == "FAIL"


@pytest.mark.anyio
async def test_selected_read_rejects_reassigned_names_before_any_io(feature_task):
    agent, host, initial = feature_task
    extra = Source(ref="waitlist", revision="r4", kind="requirement", excerpt="Notify the next waiting visitor.")
    feature = initial.feature.model_copy(update={"sources": (*initial.feature.sources, extra)})
    calls = []

    async def snapshot(key):
        calls.append("snapshot")
        return feature

    agent = replace(agent, snapshot=snapshot)
    task = await agent.inspect(feature.key)
    first, second = task.design.proposal.cases
    assert Gap(reason="untested_requirement", ref=extra.ref) in task.gaps
    audit = host.audit = from_feature(
        task,
        run="trial",
        build=EXAMPLE["BUILD"],
        pins={**EXAMPLE["PINS"], extra.ref: extra.revision},
        subjects={first.name: "seat-0", second.name: "seat-1"},
    )
    selected = audit.next(utc_now()).targets[:1]
    proposal = task.design.proposal.model_copy(
        update={
            "cases": (first.model_copy(update={"name": second.name}), second.model_copy(update={"name": first.name}))
        }
    )
    reassigned = replace(task, design=task.design.model_copy(update={"proposal": proposal}))
    calls.clear()
    with pytest.raises(RuntimeFailure) as error:
        await agent.execute(audit.run, reassigned, observe=selected)
    assert error.value.code == "PREPARED_TASK_CHANGED"
    assert not calls and not host.store.records()
    result = (await agent.execute(audit.run, task, observe=selected)).result
    assert result.design == task.design.ref and len(host.store.records()) == 1
    assert result.outcomes[0].subject == "seat-0"
