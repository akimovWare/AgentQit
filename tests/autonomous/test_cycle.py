"""Full local lifecycle, including actual process loss at a durable boundary."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys

import pytest

from qa_autonomous.adapters.local import Observatory, Rehearsal, load_profile, make_plan, read_brief
from qa_autonomous.adapters.sqlite import SQLiteStore
from qa_autonomous.core.engine import Runner, new_run
from qa_autonomous.core.plan import Plan
from qa_autonomous.core.state import Run, Scope, after
from qa_autonomous.sdk.messages import canonical, digest, utc_now
from qa_runtime.errors import RuntimeFailure


def fixture(case="pass", key="first", owner="local", *, plan=None):
    return new_run(
        plan=plan or make_plan(read_brief("demo"), case),
        owner=owner,
        request_id=key,
        profile="demo",
        provider="rehearsal",
        provider_hash=digest(load_profile("demo")),
        now=utc_now(),
    )


def runner(store, run, host=None, model=None):
    return Runner(store, host or Observatory(run.plan), model or Rehearsal(), run.provider_hash)


def dependent_plan(case="pass", *, precondition=False):
    body = make_plan(read_brief("demo"), case).model_dump(mode="json")
    body["checks"][0]["precondition"] = precondition
    body["checks"][1]["prerequisites"] = ["clear"]
    # Declare the dependent first so that simply iterating in plan order would fail.
    body["checks"].reverse()
    return Plan.model_validate_json(json.dumps(body))


def invoke(tmp_path, *args, code=0):
    call = subprocess.run(
        [sys.executable, "-m", "qa_cli.app", "auto", *args, "--state", str(tmp_path / "qa.db"), "--output", "json"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert call.returncode == code, call.stderr
    message = json.loads(call.stdout)
    assert message["schema_version"] == "1.0" and message["exit_code"] == code
    return message["result"] if not code else message["error"]


@pytest.mark.parametrize(
    ("case", "status", "verdict"),
    [
        ("pass", "COMPLETED", "PASS"),
        ("defect", "COMPLETED", "FAIL"),
        ("missing", "BLOCKED", "INCONCLUSIVE"),
        ("mixed", "BLOCKED", "FAIL"),
    ],
)
def test_verdict_is_independent_of_completion(tmp_path, case, status, verdict):
    async def test():
        store = SQLiteStore(tmp_path / "runs.db")
        run = await store.create(fixture(case))
        job = runner(store, run)
        done = await job.drive(run)
        assert job.model.closed and job.host.closed
        assert done.status == status
        first = await store.report(run.run_id, run.owner)
        second = await store.report(run.run_id, run.owner)
        assert first == second
        assert first["report"]["verdict"] == verdict
        assert first["manifest"]["snapshot"] in second["markdown"]
        assert bool(first["report"]["findings"]) == (verdict == "FAIL")
        if verdict == "FAIL":
            assert first["report"]["findings"][0]["refs"] == first["report"]["checks"][0]["refs"]
        assert bool(first["report"]["gaps"]) == (status == "BLOCKED")

    asyncio.run(test())


def test_wait_duplicate_and_resume(tmp_path):
    started = invoke(tmp_path, "run", "demo", "--case", "wait", "--request-id", "again")
    assert started["status"] == "WAITING" and started["usage"]["model_calls"] == started["usage"]["reads"] == 0
    assert invoke(tmp_path, "run", "demo", "--case", "wait", "--request-id", "again") == started
    assert invoke(tmp_path, "run", "demo", "--request-id", "again", code=7)["code"] == "REQUEST_CONFLICT"
    assert invoke(tmp_path, "status", started["run_id"]) == started
    complete = invoke(tmp_path, "resume", started["run_id"])
    assert complete["status"] == "COMPLETED" and complete["usage"]["reads"] == 2
    assert invoke(tmp_path, "resume", started["run_id"]) == complete


def test_process_death_after_record(tmp_path):
    program = """
import asyncio,os,sys
from pathlib import Path
from qa_autonomous.adapters.sqlite import SQLiteStore
from qa_cli.app import main
original=SQLiteStore.save
async def crash(self,run,event,now):
    saved=await original(self,run,event,now)
    if event=="observation_recorded":
        os._exit(47)
    return saved
SQLiteStore.save=crash
main()
"""
    process = subprocess.run(
        [sys.executable, "-c", program, "auto", "run", "demo", "--state", str(tmp_path / "qa.db")],
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert process.returncode == 47, process.stderr
    with sqlite3.connect(tmp_path / "qa.db") as db:
        raw = json.loads(db.execute("SELECT state FROM runs").fetchone()[0])
    assert len(raw["records"]) == 1
    complete = invoke(tmp_path, "resume", raw["run_id"])
    assert complete["verdict"] == "PASS" and complete["usage"]["reads"] == 2
    with sqlite3.connect(tmp_path / "qa.db") as db:
        rows = json.loads(db.execute("SELECT state FROM runs").fetchone()[0])["records"]
    assert rows["clear"] == raw["records"]["clear"]
    assert len({r["observation"]["session_id"] for r in rows.values()}) == 2


@pytest.mark.anyio
async def test_resume_dependent_check_from_sqlite(tmp_path):
    path = tmp_path / "qa.db"
    store = SQLiteStore(path)
    plan = dependent_plan()
    run = await store.create(fixture(plan=plan))
    paused = await runner(store, run).drive(run, steps=1)
    assert list(paused.records) == ["clear"]
    assert paused.calls == paused.reads == 1
    assert paused.public()["plan"][0]["prerequisites"] == ["clear"]
    with sqlite3.connect(path) as db:
        raw, checksum = db.execute("SELECT state, checksum FROM runs").fetchone()
    assert raw == canonical(paused) and checksum == digest(paused)
    duplicate = raw.replace(b'"prerequisites":["clear"]', b'"prerequisites":["clear"],"prerequisites":[]')
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        Run.model_validate_json(duplicate)
    await store.aclose()

    # Resume in a separate process with only the saved run ID and database.
    resumed = invoke(tmp_path, "resume", run.run_id)
    assert resumed["status"] == "COMPLETED" and resumed["verdict"] == "PASS"
    assert resumed["usage"]["model_calls"] == resumed["usage"]["reads"] == 2
    reopened = SQLiteStore(path)
    saved = await reopened.load(run.run_id, run.owner)
    assert saved.plan.model_dump_json() == plan.model_dump_json()
    assert saved.plan.ref == plan.ref
    first, second = saved.records["clear"], saved.records["service"]
    assert first == paused.records["clear"]
    assert first.observation.session_id != second.observation.session_id
    assert second.refs == (first.ref,)
    bundle = await reopened.report(run.run_id, run.owner)
    report = bundle["report"]
    assert report == saved.snapshot and report["plan_ref"] == plan.ref
    assert bundle["manifest"]["snapshot"] == digest(report)
    assert {c["check_id"]: c["refs"] for c in report["checks"]} == {
        "clear": [first.ref],
        "service": [second.ref, first.ref],
    }
    assert invoke(tmp_path, "resume", run.run_id) == resumed
    assert await reopened.report(run.run_id, run.owner) == bundle


@pytest.mark.anyio
@pytest.mark.parametrize(("precondition", "verdict"), [(False, "FAIL"), (True, "INCONCLUSIVE")])
async def test_dependent_check_requires_a_pass(tmp_path, precondition, verdict):
    store = SQLiteStore(tmp_path / "runs.db")
    plan = dependent_plan("defect", precondition=precondition)
    run = await store.create(fixture(plan=plan))
    done = await runner(store, run).drive(run)
    assert done.status == "BLOCKED" and done.calls == done.reads == 1
    assert list(done.records) == ["clear"]
    report = (await store.report(run.run_id, run.owner))["report"]
    assert report["verdict"] == done.records["clear"].assessment.verdict == verdict
    skipped = next(c for c in report["checks"] if c["check_id"] == "service")
    assert skipped["verdict"] == "INCONCLUSIVE" and skipped["gap"] == "UNMET_DEPENDENCY"
    assert skipped["refs"] == []


@pytest.mark.anyio
@pytest.mark.parametrize("offset", [-1, 600])
async def test_prerequisite_outside_its_window_blocks_resume_before_a_new_call(tmp_path, offset):
    store = SQLiteStore(tmp_path / "runs.db")
    run = await store.create(fixture(plan=dependent_plan()))
    paused = await runner(store, run).drive(run, steps=1)
    job = runner(store, paused)
    job.clock = lambda: after(paused.records["clear"].observation.observed_at, offset)
    done = await job.drive(await store.load(run.run_id, run.owner))
    assert done.status == "BLOCKED" and done.reason == "STALE_PRECONDITION"
    assert done.calls == done.reads == 1 and list(done.records) == ["clear"]


@pytest.mark.anyio
async def test_dependent_observation_cannot_predate_a_pass(tmp_path):
    store = SQLiteStore(tmp_path / "runs.db")
    run = await store.create(fixture(plan=dependent_plan()))
    paused = await runner(store, run).drive(run, steps=2)
    record = paused.records.pop("service")
    first = paused.records["clear"].observation.observed_at
    for stamp in (after(first, -1), first):
        fact = record.observation.model_copy(update={"started_at": stamp, "observed_at": stamp})
        paused.pending = Scope(**fact.model_dump(include=set(Scope.model_fields)))
        paused.pending_phase = "read"
        if stamp < first:
            with pytest.raises(RuntimeFailure) as error:
                paused.accept(paused.plan.checks[0], fact, record.assessment, first)
            assert error.value.code == "STALE_PRECONDITION" and "service" not in paused.records
        else:
            paused.accept(paused.plan.checks[0], fact, record.assessment, first)
            assert paused.records["service"].observation.observed_at == first


@pytest.mark.anyio
@pytest.mark.parametrize("damage", ["missing", "failed", "earlier"])
async def test_finalization_rejects_invalid_prerequisite_evidence(tmp_path, damage):
    store = SQLiteStore(tmp_path / "runs.db")
    run = await store.create(fixture(plan=dependent_plan()))
    paused = await runner(store, run).drive(run, steps=2)
    original = paused.records.copy()
    if damage == "missing":
        del paused.records["clear"]
    elif damage == "failed":
        record = paused.records["clear"]
        failed = record.assessment.model_copy(update={"verdict": "FAIL"})
        paused.records["clear"] = record.model_copy(update={"assessment": failed})
    else:
        record = paused.records["service"]
        earlier = after(paused.records["clear"].observation.observed_at, -1)
        fact = record.observation.model_copy(update={"started_at": earlier, "observed_at": earlier})
        paused.records["service"] = record.model_copy(update={"observation": fact, "checksum": digest(fact)})
    before = paused.model_dump_json()
    for _ in range(2):
        with pytest.raises(RuntimeFailure) as error:
            paused.finish(utc_now())
        assert error.value.code == "CORRUPT_EVIDENCE" and paused.model_dump_json() == before
    paused.records = original
    paused.finish(utc_now())
    assert paused.status == "FINALIZING" and paused.snapshot["verdict"] == "PASS"


def test_cancel_is_terminal(tmp_path):
    paused = invoke(tmp_path, "run", "--steps", "1", "--case", "mixed")
    stopped = invoke(tmp_path, "cancel", paused["run_id"])
    assert (stopped["status"], stopped["verdict"]) == ("CANCELLED", "FAIL")
    assert invoke(tmp_path, "resume", paused["run_id"]) == stopped
    assert invoke(tmp_path, "cancel", paused["run_id"]) == stopped


def test_one_owner_one_request_one_writer(tmp_path):
    async def test():
        store = SQLiteStore(tmp_path / "runs.db")
        a, b = await asyncio.gather(store.create(fixture()), store.create(fixture()))
        assert a.run_id == b.run_id
        with pytest.raises(RuntimeFailure, match="authorize") as error:
            await store.create(fixture(owner="other"))
        assert error.value.code == "RUN_NOT_FOUND"
        results = await asyncio.gather(runner(store, a).drive(a), runner(store, b).drive(b), return_exceptions=True)
        assert {getattr(item, "code", None) for item in results} == {None, "STALE_WRITER"}
        assert (await store.load(a.run_id, a.owner)).reads == 2

    asyncio.run(test())


def test_unknown_usage_survives_late_recovery_without_an_invented_charge(tmp_path):
    class Lost(Rehearsal):
        async def decide(self, step):
            raise asyncio.CancelledError

    async def test():
        store = SQLiteStore(tmp_path / "run.db")
        run = await store.create(fixture())
        model = Lost()
        with pytest.raises(asyncio.CancelledError):
            await runner(store, run, model=model).drive(run)
        assert model.closed
        saved = await store.load(run.run_id, run.owner)
        assert saved.calls == 1 and saved.reads == 0 and saved.pending_phase == "model"
        with pytest.raises(RuntimeFailure):
            await runner(store, saved).drive(saved)
        job = runner(store, saved)
        job.clock = lambda: after(saved.created_at, 100)
        done = await job.drive(saved)
        assert done.status == "BLOCKED" and done.calls == 1 and done.unknown_usage and done.reserved == 0

    asyncio.run(test())


def test_no_report_before_manifest_or_after_tampering(tmp_path):
    async def test():
        db = tmp_path / "runs.db"
        store = SQLiteStore(db)
        run = await store.create(fixture())
        with pytest.raises(RuntimeFailure):
            await store.report(run.run_id, run.owner)
        await runner(store, run).drive(run)
        with sqlite3.connect(db) as con:
            con.execute("UPDATE reports SET markdown=?", (b"tampered",))
        with pytest.raises(RuntimeFailure):
            await store.report(run.run_id, run.owner)

    asyncio.run(test())


def test_default_runner_keeps_metering_past_old_thresholds(tmp_path):
    from qa_autonomous.sdk.messages import Usage

    class Metered(Rehearsal):
        async def decide(self, step):
            assert step.token_ceiling is None
            assert len(step.facts) <= 64
            reply = await super().decide(step)
            missing = step.checks == ("slot-34",)
            usage = Usage(
                input_tokens=None if missing else 5000, output_tokens=None if missing else 2, meter_complete=not missing
            )
            return reply.model_copy(update={"usage": usage})

    async def perform():
        base = make_plan(read_brief("demo"), "pass")
        assert base.max_tokens is base.max_reads is base.max_calls is None
        checks = tuple(
            base.checks[0].model_copy(update={"check_id": f"slot-{i}", "criterion": f"sky-{i}"}) for i in range(70)
        )
        plan = type(base)(**{**base.model_dump(), "checks": checks})
        store = SQLiteStore(tmp_path / "meter.db")
        queued = await store.create(
            new_run(
                plan=plan,
                owner="local",
                request_id="check",
                profile="demo",
                provider="rehearsal",
                provider_hash=digest(load_profile("demo")),
                now=utc_now(),
            )
        )
        first = await runner(store, queued, model=Metered()).drive(queued, steps=36)
        assert first.unknown_usage and first.status == "RUNNING"
        resumed = await store.load(queued.run_id, "local")
        final = await runner(store, resumed, model=Metered()).drive(resumed)
        assert final.status == "COMPLETED" and final.public()["verdict"] == "PASS"
        assert final.calls == final.reads == len(final.records) == 70
        assert final.unknown_usage and final.tokens == 69 * 5002 and final.reserved == 0

    asyncio.run(perform())


def test_legacy_explicit_limits_are_preserved():
    from pydantic import ValidationError

    base = make_plan(read_brief("demo"), "pass")
    original = {**base.model_dump(), "max_tokens": 100000, "max_reads": 9, "max_calls": 32}
    restored = type(base)(**original)
    assert restored.ref == "plan-" + digest(original)
    with pytest.raises(ValidationError):
        type(base)(**{**original, "max_calls": 1})


@pytest.mark.anyio
async def test_failed_setup_does_not_prevent_an_independent_read(tmp_path):
    plan = make_plan(read_brief("demo"), "pass")
    setup, independent = plan.checks
    dependent = independent.model_copy(update={"check_id": "linked", "prerequisites": (setup.check_id,)})
    plan = Plan(
        **{
            **plan.model_dump(),
            "checks": (
                setup.model_copy(
                    update={"precondition": True, "rule": "deny", "expectation": "Setup must be unavailable."}
                ),
                dependent,
                independent,
            ),
        }
    )
    store = SQLiteStore(tmp_path / "independent.db")
    try:
        run = await store.create(fixture(plan=plan))
        done = await runner(store, run).drive(run)
        assert done.calls == done.reads == 2
        assert list(done.records) == [setup.check_id, independent.check_id]
        assert done.records[setup.check_id].assessment.verdict == "INCONCLUSIVE"
        assert done.records[independent.check_id].assessment.verdict == "PASS"
        assert done.gaps["linked"] == "UNMET_DEPENDENCY"
        assert done.snapshot["verdict"] == "INCONCLUSIVE"
    finally:
        await store.aclose()


@pytest.mark.parametrize("task", ["demo", "examples/autonomous/observatory.json"])
def test_cli_identifies_the_demo_in_plan_status_and_both_report_views(tmp_path, task):
    started = invoke(tmp_path, "run", task, "--steps", "1")
    assert started["mode"] == "demo" and started["project"] == "observatory"
    run_id = started["run_id"]
    assert invoke(tmp_path, "status", run_id) == started
    finished = invoke(tmp_path, "resume", run_id)
    assert finished["mode"] == "demo" and finished["verdict"] == "PASS"
    result = invoke(tmp_path, "report", run_id)
    assert result["report"]["mode"] == "demo"
    assert result["markdown"].startswith("# QA demo report ")


@pytest.mark.parametrize(
    "change",
    [
        {"goal": "Check whether a cancelled order disappears from the list.", "revision": "rev2", "site": "orders"},
        {"goal": "Check whether a cancelled order disappears from the list."},
        {"revision": "new-rules"},
        {"site": "orders"},
    ],
)
def test_unsupported_goal_is_blocked_before_provider_or_state(tmp_path, change):
    path = tmp_path / "brief.json"
    path.write_text(json.dumps(read_brief("demo").model_dump() | change))
    error = invoke(tmp_path, "run", str(path), "--profile", "nonexistent", code=7)
    assert error["code"] == "UNSUPPORTED_GOAL"
    assert "cancelled" not in json.dumps(error)
    assert not (tmp_path / "qa.db").exists()


def test_ambiguous_brief_is_invalid(tmp_path):
    path = tmp_path / "brief.json"
    path.write_text('{"goal":"unrelated",' + read_brief("demo").model_dump_json()[1:])
    assert invoke(tmp_path, "run", str(path), code=7)["code"] == "INVALID_BRIEF"


@pytest.mark.anyio
async def test_cli_cannot_resume_an_embedded_task_as_demo(tmp_path):
    plan = make_plan(read_brief("demo"), "pass").model_copy(update={"mode": "task"})
    run = await SQLiteStore(tmp_path / "qa.db").create(fixture(plan=plan))
    assert invoke(tmp_path, "resume", run.run_id, code=7)["code"] == "UNSUPPORTED_GOAL"


@pytest.mark.anyio
async def test_trial_import_runs_is_read_only(tmp_path):
    from qa_autonomous.adapters.history import trial_import

    path = tmp_path / "demo.db"
    store = SQLiteStore(path)
    run = await store.create(fixture())
    with pytest.raises(RuntimeFailure) as exc:
        await trial_import(path, instance="old", owner=run.owner)
    assert exc.value.code == "REPORT_PENDING"
    await runner(store, run).drive(run)
    report = await store.report(run.run_id, run.owner)
    original = path.read_bytes()
    inventory = await trial_import(path, instance="old", owner=run.owner)
    assert len(inventory) == 1 and inventory[0].store == "runs"
    assert inventory[0].manifest_hash == digest(report["manifest"])
    assert inventory[0].run_id == run.run_id and inventory[0].verdict == "PASS"
    assert await trial_import(path, instance="old", owner=run.owner, expected=inventory) == inventory
    with pytest.raises(RuntimeFailure) as exc:
        await trial_import(path, instance="different", owner=run.owner, expected=inventory)
    assert exc.value.code == "INVENTORY_CHANGED"
    with pytest.raises(RuntimeFailure):
        await trial_import(path, instance="old", owner="other")
    assert original == path.read_bytes()
    assert await store.report(run.run_id, run.owner) == report
    with sqlite3.connect(path) as db:
        db.execute("UPDATE runs SET request_id='changed'")
    db.close()
    with pytest.raises(RuntimeFailure) as exc:
        await trial_import(path, instance="old", owner=run.owner)
    assert exc.value.code == "CORRUPT_STATE"
