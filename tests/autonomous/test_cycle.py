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
from qa_autonomous.core.state import after
from qa_autonomous.sdk.messages import digest, utc_now
from qa_runtime.errors import RuntimeFailure


def fixture(case="pass", key="first", owner="local"):
    return new_run(
        plan=make_plan(read_brief("demo"), case),
        owner=owner,
        request_id=key,
        profile="demo",
        provider="rehearsal",
        provider_hash=digest(load_profile("demo")),
        now=utc_now(),
    )


def runner(store, run, host=None, model=None):
    return Runner(store, host or Observatory(run.plan), model or Rehearsal(), run.provider_hash)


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
