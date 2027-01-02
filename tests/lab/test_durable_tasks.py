"""Exercise intake, proposal replay and independent evidence on a shared read operation."""

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest
from pydantic import ValidationError

from examples.autonomous.obligations import SETTINGS, TASK, Script, approved, catalog, read, review
from qa_autonomous.adapters.tasks import ledger, run_task
from qa_autonomous.core.state import after
from qa_autonomous.feature.cycle_state import Check, Profile, Sample
from qa_autonomous.feature.obligations import ProjectPolicy
from qa_autonomous.sdk.design import Binding, Feature, Objective, Source
from qa_autonomous.sdk.messages import digest, utc_now
from qa_runtime.errors import RuntimeFailure
from qa_runtime.security import SecretRedactor
from qa_runtime.work import Finding, Key

pytestmark = pytest.mark.anyio
KEY = Key(project="warehouse", request_id="submit")


class Spy(Script):
    calls = 0

    async def complete(self, prompt):
        self.calls += 1
        return await super().complete(prompt)


@pytest.fixture
def host(tmp_path):
    registry = catalog()
    return dict(
        policy=ProjectPolicy.load(SETTINGS),
        registry=registry,
        profile=approved(registry),
        state=tmp_path / "cycle.db",
        request_id=KEY.request_id,
        provider=Spy(),
        reader=read,
        auditor=review,
    )


async def test_intake_precedes_model_and_is_durable_after_interruption(host):
    work = ledger(host["state"])
    started = asyncio.Event()

    class Hanging(Spy):
        async def complete(self, prompt):
            started.set()
            await asyncio.Event().wait()

    first = asyncio.create_task(run_task(TASK, **{**host, "provider": Hanging()}))
    await asyncio.wait_for(started.wait(), timeout=5)
    pending = await work.get(KEY)
    assert pending.status == "planning" and pending.attempt
    assert pending.submission.source_hash == host["profile"].feature.ref
    assert pending.submission.revision == "v1" and pending.submission.task == TASK
    assert {r.id for r in pending.submission.requirements} == {"status", "free", "onhand"}
    assert (await run_task(TASK, **host)).work == pending
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert (await run_task(TASK, **host)).work == pending
    assert host["provider"].calls == 0 and not host["state"].exists()


async def test_durable_refusal_private_and_conflicts(host):
    class Broken(Spy):
        def answer(self, prompt):
            assert "private-marker" not in prompt.data
            raise ValueError("raw provider diagnostic")

    host["provider"] = Broken()
    redactor = SecretRedactor()
    redactor.register("private-marker")
    task = TASK + " private-marker"
    first = await run_task(task, redactor=redactor, **host)
    assert host["policy"].contracts["stock.status"].type == "string"
    assert first.work.reason == "MODEL_UNAVAILABLE" and first.work.status == "declined"
    assert first == await run_task(task, redactor=redactor, **host)
    assert first.cycle is None and not host["state"].exists()
    raw = ledger(host["state"]).path.read_bytes()
    assert b"private-marker" not in raw and b"raw provider diagnostic" not in raw
    for changes in (
        dict(task=task + "!"),
        dict(profile=host["profile"].model_copy(update={"build": "other"})),
        dict(policy=host["policy"].model_copy(update={"max_reads": 1})),
    ):
        with pytest.raises(RuntimeFailure) as exc:
            await run_task(**{**host, "task": task, "redactor": redactor, **changes})
        assert exc.value.code == "REQUEST_CONFLICT"
    assert host["provider"].calls == 1


async def test_replay_and_link_verified_failure_to_one_followup(host):
    work = ledger(host["state"])
    start = await run_task(TASK, steps=1, **host)
    assert start.work.execution == start.cycle.run_id and not start.cycle.terminal
    host["provider"] = Spy()
    finished = await run_task(TASK, **host)
    assert finished.cycle.snapshot()["verdict"] == "FAIL"
    assert len(finished.work.results) == 3 and not host["provider"].calls
    assert finished == await run_task(TASK, **host)
    result = next(r for r in finished.work.results if r.card == "onhand")
    assert result.fact in {digest(s) for s in finished.cycle.samples}
    add = Finding(
        command_id="investigate", expected_version=1, parent=result.card, fact=result.fact, title="Check inventory"
    )
    assert await work.apply(KEY, add) == await work.apply(KEY, add)
    again = await run_task(TASK, **host)
    assert again.cycle == finished.cycle and len(again.work.cards) == 4 and not host["provider"].calls
    host["state"].unlink()
    with pytest.raises(RuntimeFailure) as exc:
        await run_task(TASK, **host)
    assert exc.value.code == "EXECUTION_CONFLICT"


async def test_proposal_integrity_and_partial_coverage(host):
    host["policy"] = host["policy"].model_copy(update={"max_reads": 1})
    result = await run_task(TASK, **host)
    assert result.cycle.snapshot()["verdict"] == "INCONCLUSIVE"
    assert result.work.open_requirements and len(result.work.results) < len(result.work.cards)
    with closing(sqlite3.connect(ledger(host["state"]).path)) as db:
        db.execute("UPDATE planning_attempts SET proposal=x'7b7d'")
        db.commit()
    with pytest.raises(RuntimeFailure) as exc:
        await run_task(TASK, **host)
    assert exc.value.code == "CORRUPT_PROPOSAL"


class Pages(Spy):
    omit = None

    def answer(self, prompt):
        data = json.loads(prompt.data)
        if prompt.turn == 1:
            assert "stock.events" not in prompt.data and "objectives" not in prompt.data
            return {
                "changes": ["change"],
                "facts": [
                    dict(source="rule", queries=["events"], category="mandatory", behavior=name, signal=name)
                    for name in ("members", "totalElements", "neighbor")
                    if name != self.omit
                ],
            }
        if "context" in data:
            return {
                "values": {
                    k: {"members": "ids_7_8", "totalElements": 13}[v["behavior"]] for k, v in data["facts"].items()
                }
            }
        assert all(f["fact"] != "neighbor" for f in data["facts"].values())
        op = next(k for k, c in data["candidates"].items() if c["operation"] == "stock.events")
        return {"choices": {k: dict(key=op, refinement=None) for k in data["facts"]}}


@pytest.fixture
def pages(host):
    op = "stock.events"
    settings = json.loads(SETTINGS.read_text())
    settings["search"]["mode"] = "full"
    settings["results"] = [
        dict(operation=op, signal="members", type="string", description="Ordered event IDs on this page, ids_X_Y"),
        dict(operation=op, signal="totalElements", type="integer", description="Total matching event count"),
        dict(operation=op, signal="neighbor", type="integer", description="Count for a different warehouse"),
    ]
    policy = ProjectPolicy.model_validate_json(json.dumps(settings))
    registry = host["registry"]
    checks = tuple(
        Check(
            binding=Binding(capability=name, operation=op, definition_sha256=digest(registry.describe(op))),
            expected=value,
        )
        for name, value in (("members", "ids_7_8"), ("totalElements", 13))
    )
    profile = Profile(
        project=KEY.project,
        subject="east",
        build="current",
        catalog=digest(registry.ids()),
        checks=checks,
        feature=Feature(
            schema="qa.feature/v1",
            key="events",
            title="Event page",
            revision="r1",
            sources=(
                Source(ref="change", kind="change", revision="r2", excerpt="The events query now paginates."),
                Source(
                    ref="rule",
                    kind="requirement",
                    revision="r2",
                    excerpt="East shows IDs 7 and 8 in that order. There are 13 matching events.",
                ),
            ),
            objectives=tuple(
                Objective(name=c.binding.capability, capability=c.binding.capability, source="rule", factors=())
                for c in checks
            ),
        ),
    )
    return {**host, "provider": Pages(), "profile": profile, "policy": policy}


@pytest.mark.parametrize(
    ("ids", "total", "verdicts"),
    [([7, 8], 13, ["PASS", "PASS"]), ([7, 9], 13, ["FAIL", "PASS"]), ([7, 8], 12, ["PASS", "FAIL"])],
)
async def test_separate_facts_on_same_rule_and_operation(pages, ids, total, verdicts):
    seen = set()

    async def page(ticket):
        now = utc_now()
        seen.add(ticket.binding.capability)
        projection = {"members": "ids_" + "_".join(map(str, ids)), "totalElements": total}
        return Sample(
            ticket=ticket, value=projection[ticket.binding.capability], observed_at=now, valid_until=after(now, 300)
        )

    pages["reader"] = page
    result = await run_task("Check east", **pages)
    assert result.coverage.covered == ("members", "totalElements")
    assert [f.signal for f in result.coverage.advisory] == ["neighbor"]
    assert seen == {"members", "totalElements"}
    report = result.cycle.snapshot()
    by_ref = {digest(s): s.ticket.binding.capability for s in result.cycle.samples}
    observed = {by_ref[c["evidence"]["refs"][0]]: c["verdict"] for c in report["audit"]["checks"]}
    assert observed == dict(zip(("members", "totalElements"), verdicts, strict=True))
    assert report["verdict"] == ("FAIL" if "FAIL" in verdicts else "PASS")
    assert len(result.work.results) == 2 and result == await run_task("Check east", **pages)
    assert pages["provider"].calls == 3


@pytest.mark.parametrize("omitted", ["members", "totalElements"])
async def test_missing_one_required_fact_cannot_pass(pages, omitted):
    pages["provider"].omit = omitted
    result = await run_task("Check east", **pages)
    assert result.work.reason == "COVERAGE_GAP" and result.cycle is None
    assert omitted in result.work.open_requirements
    assert (omitted, "MISSING_OBLIGATION") in {(g.ref, g.reason) for g in result.coverage.gaps}
    assert not pages["state"].exists()
    assert result == await run_task("Check east", **pages) and pages["provider"].calls == 3


async def test_named_signals_must_be_unambiguous(pages):
    with pytest.raises(RuntimeFailure) as exc:
        _ = pages["policy"].contracts
    assert exc.value.code == "SIGNAL_REQUIRED"
    policy = pages["policy"].model_dump(mode="json")
    for signal in ("members", None):
        policy["results"][1]["signal"] = signal
        with pytest.raises(ValidationError):
            ProjectPolicy.model_validate_json(json.dumps(policy))


@pytest.mark.parametrize(
    "corrupt",
    [
        "UPDATE cycle_log SET checksum='invalid' WHERE position=0",
        "DELETE FROM cycle_log WHERE position=1",
        "UPDATE cycle_log SET project='other'",
        "UPDATE reports SET document=x'7b7d'",
        "UPDATE reports SET run_id='unknown'",
    ],
)
async def test_trial_import_verifies_every_position_and_original_bundle(host, corrupt):
    from qa_autonomous.adapters.cycles import SQLiteCycles
    from qa_autonomous.adapters.history import trial_import

    result = await run_task(TASK, **host)
    path = host["state"]
    original = path.read_bytes()
    inventory = await trial_import(path, instance="local", owner="operator")
    assert inventory[0].snapshot_hash == digest(result.cycle.snapshot())
    assert inventory[0].store == "cycle_log" and inventory[0].verdict == "FAIL"
    assert path.read_bytes() == original
    assert (await SQLiteCycles(path).report(KEY.project, KEY.request_id))["report"] == result.cycle.snapshot()
    with closing(sqlite3.connect(path)) as db:
        db.execute(corrupt)
        db.commit()
    with pytest.raises(RuntimeFailure):
        await trial_import(path, instance="local", owner="operator")


async def test_reconcile_after_publication_without_redispatch(host):
    work = ledger(host["state"])
    await run_task(TASK, steps=1, **host)
    with closing(sqlite3.connect(work.path)) as db:
        db.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON commands WHEN NEW.command_id='publish'
                      BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with pytest.raises(RuntimeFailure) as exc:
            await run_task(TASK, **host)
        assert exc.value.code == "WORK_CONFLICT"
        assert (await work.get(KEY)).open_requirements
        db.execute("DROP TRIGGER interrupt")

    async def unexpected(_):
        pytest.fail("Terminal reports must restore results without reading or reviewing again")

    host.update(reader=unexpected, auditor=unexpected, provider=Spy())
    result = await run_task(TASK, **host)
    assert not result.work.open_requirements and len(result.work.results) == 3
    assert not host["provider"].calls and result.cycle.terminal
    assert [e.command_id for e in await work.history(KEY)] == ["submit", "decide", "attach", "publish"]


async def test_existing_legacy_cycle_is_not_planned_again(host):
    await run_task(TASK, **host)
    ledger(host["state"]).path.unlink()
    host["provider"] = Spy()
    result = await run_task(TASK, **host)
    assert result.work.reason == "EXISTING_CYCLE" and not host["provider"].calls
