"""Real AgentQit sessions, work database and offline decisions across process boundaries."""

import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from examples.autonomous.investigate import SETTINGS, Port, Script, approved, run
from qa_autonomous.adapters.agentqit import PythonReader
from qa_autonomous.sdk.messages import digest
from qa_runtime.adapters.board import Board
from qa_runtime.adapters.sqlite_work import SQLiteWork
from qa_runtime.decisions import Limits
from qa_runtime.errors import RuntimeFailure
from qa_runtime.work import Budget, Key, Reconcile, Revision, Revoke

pytestmark = pytest.mark.anyio
KEY = Key(project="warehouse", request_id="review")


def task(tmp_path, case="match", **changes):
    limits = Limits.model_validate_json(SETTINGS.read_bytes())
    return dict(
        state=tmp_path / "work.db",
        request_id=KEY.request_id,
        rules=approved(case),
        limits=Limits(**{**limits.model_dump(), **changes}),
        port=Port(case),
        provider=Script(),
    )


async def test_repair_is_bounded_verified_and_visible_on_the_same_board(tmp_path):
    args = task(tmp_path)
    result = await run(**args)
    report = result.report
    assert report.verdict == "PASS" and report.reason == "FINISHED"
    assert args["port"].calls == ["page", "detail"]
    assert report.usage == Budget(calls=4, tokens=80, reads=2)
    packets = [json.loads(p.data) for p in args["provider"].calls]
    assert [p["remaining"]["reads"] for p in packets] == [8, 8, 7, 6]
    assert packets[1]["remaining"] == dict(calls=9, tokens=5980, reads=8, repairs=1)
    assert packets[1]["refusal"] == dict(
        fact="members", rule="order-lines", reason="ACTION_NOT_ALLOWED", allowed=["page"], refs=[]
    )
    assert packets[2]["observations"][0]["fields"] == dict(children=[271, 314], members=[41, 52], total=120)
    assert packets[3]["observations"][1]["ref"] == "R2"
    assert not any(
        word in json.dumps(packets)
        for word in ("session_", "attempt_", "untrusted-text", "unrelated", "warehouse.invalid")
    )
    assert b"untrusted-text" not in args["state"].read_bytes()
    board = Board(args["state"], project=KEY.project)
    try:
        (item,) = (await board.task(KEY.request_id)).tasks
        changes = await board.events(request_id=KEY.request_id)
        assert item.version == report.plan_version == 3 and not item.open_requirements
        assert len(item.cards) == 3 and all(c.state == "done" for c in item.cards)
        assert "children" not in item.model_dump_json()
        events = [e.kind for e in changes.events]
        assert events.count("refused") == 1 and events.count("observed") == 2 and events[-1] == "published"
    finally:
        await board.aclose()
    assert await run(**args) == result
    assert len(args["provider"].calls) == 4 and len(args["port"].calls) == 2


@pytest.mark.parametrize(
    ("case", "verdict", "reason", "check", "reads"),
    [
        ("defect", "FAIL", "FINISHED", "REPRODUCED", 4),
        ("transient", "INCONCLUSIVE", "UNRESOLVED_OBSERVATION", "CONFLICTING_EVIDENCE", 4),
        ("missing", "INCONCLUSIVE", "NO_PROGRESS", "MISSING_CHILDREN", 3),
        ("wrong", "INCONCLUSIVE", "NO_PROGRESS", "WRONG_OWNER", 3),
        ("outage", "INCONCLUSIVE", "NO_PROGRESS", "HTTP_503", 2),
    ],
)
async def test_evidence_not_provider_decides_outcome(tmp_path, case, verdict, reason, check, reads):
    args = task(tmp_path, case, max_stalls=1 if case == "defect" else 2)
    report = (await run(**args)).report
    assert (report.verdict, report.reason, report.checks[0].reason) == (verdict, reason, check)
    assert len(args["port"].calls) == report.usage.reads == reads
    receipts = {s.observation.ref: s.observation for s in report.steps if s.observation}
    assert set(report.checks[0].refs) == set(receipts)
    assert len({(o.session, o.attempt) for o in receipts.values()}) == reads
    if case == "defect":
        assert [o.action for o in receipts.values()] == ["page", "detail"] * 2
        assert receipts["R1"].fields["children"] == []
        assert receipts["R2"].fields["children"] == [271, 314]
        assert all(c.state == "resolved" for c in report.checks[1:])
    assert "private-error" not in report.model_dump_json()


async def test_host_only_reference_detects_shared_omission(tmp_path):
    args = task(tmp_path, "both")
    args["rules"] = args["rules"].model_copy(update={"reference": (185,)})
    report = (await run(**args)).report
    assert report.verdict == "FAIL"
    assert [c.state for c in report.checks] == ["resolved"] * 3 + ["discrepancy"]
    assert all("185" not in p.data for p in args["provider"].calls)


@pytest.mark.parametrize(
    ("limit", "reason", "calls", "reads"),
    [
        (dict(context_units=1), "CONTEXT_LIMIT", 0, 0),
        (dict(repairs=0), "REPAIR_LIMIT", 1, 0),
        (dict(budget=Budget(calls=1, tokens=100, reads=4)), "MODEL_LIMIT", 1, 0),
        (dict(budget=Budget(calls=5, tokens=21, reads=4)), "MODEL_LIMIT", 2, 0),
        (dict(budget=Budget(calls=6, tokens=500, reads=1)), "READ_LIMIT", 3, 1),
    ],
)
async def test_limits_survive_resume_without_extra_io(tmp_path, limit, reason, calls, reads):
    args = task(tmp_path, **limit)
    report = (await run(**args)).report
    assert report.verdict == "INCONCLUSIVE" and report.reason == reason
    assert report.usage == Budget(calls=calls, reads=reads, tokens=calls * 20)
    assert len(args["provider"].calls) == calls and len(args["port"].calls) == reads
    if reason == "REPAIR_LIMIT":
        assert report.steps[-1].refusal.fact == "members"
        assert report.steps[-1].refusal.allowed == ("page",)
    assert (await run(**args)).report == report
    assert len(args["provider"].calls) == calls and len(args["port"].calls) == reads


async def test_each_repair_is_rechecked_against_latest_receipt(tmp_path):
    args = task(tmp_path, repairs=3)

    class Bad(Script):
        def choose(self, prompt):
            original = super().choose(prompt)
            if prompt.turn == 3:
                return {**original, "action": "finish"}
            if prompt.turn == 4:
                return {**original, "refs": []}
            if prompt.turn == 5:
                return {**original, "rule": "different"}
            return original

    args["provider"] = Bad()
    report = (await run(**args)).report
    assert report.reason == "REPAIR_LIMIT"
    assert [s.refusal.reason for s in report.steps if s.refusal] == [
        "ACTION_NOT_ALLOWED",
        "MISSING_OBLIGATION",
        "LATEST_REFERENCE_REQUIRED",
        "RULE_MISMATCH",
    ]
    assert report.steps[-1].refusal.refs == ("R1",) and args["port"].calls == ["page"]


async def test_actual_process_exit_after_choice_and_after_read(tmp_path):
    state = tmp_path / "cli.db"
    cmd = [sys.executable, "-m", "examples.autonomous.investigate", "--state", str(state), "--request-id", "cli"]

    def start(*extra):
        return json.loads(subprocess.check_output([*cmd, *extra], cwd=Path(__file__).resolve().parents[2]))

    first = start("--steps", "2")
    assert first["report"] is None and first["steps"][1]["reply"]["choice"]["action"] == "page"
    second = start("--steps", "1")
    assert second["report"] is None and second["steps"][:2] == first["steps"]
    assert second["steps"][2]["observation"]["ref"] == "R1"
    finished = start()["report"]
    assert finished["steps"][:3] == second["steps"] and finished["usage"] == dict(calls=4, tokens=80, reads=2)
    assert finished == start()["report"]


async def test_crash_in_flight_requires_explicit_reconciliation(tmp_path):
    class Lost(Script):
        async def complete(self, prompt):
            raise RuntimeError("sensitive diagnostics")

    args = task(tmp_path)
    with pytest.raises(RuntimeFailure) as err:
        await run(**{**args, "provider": Lost()})
    assert err.value.code == "OUTCOME_UNKNOWN"
    assert (await run(**args)).pending == "sent"
    work = SQLiteWork(args["state"])
    try:
        fence = (await work.get(KEY)).assignments[0].fence
        await work.apply(KEY, Revoke(command_id="lost", fence=fence))
        assert (await run(**args)).pending == "unknown"
        assert not args["provider"].calls
        await work.apply(
            KEY,
            Reconcile(
                command_id="verified", fence=fence, evidence=digest("not sent"), used=Budget(calls=0, tokens=0, reads=0)
            ),
        )
    finally:
        await work.aclose()
    assert (await run(**args)).report.verdict == "PASS"


async def test_one_worker_only_and_revocation_before_get(tmp_path):
    entered = asyncio.Event()
    resume = asyncio.Event()

    class Wait(Script):
        async def complete(self, prompt):
            entered.set()
            await resume.wait()
            return await super().complete(prompt)

    args = task(tmp_path, repairs=1)
    args["provider"] = Wait()
    worker = asyncio.create_task(run(**args, steps=2))
    await asyncio.wait_for(entered.wait(), 5)
    assert (await run(**args)).pending == "sent"
    resume.set()
    assert (await worker).report is None
    report = (await run(**args, enabled=lambda: False)).report
    assert report.reason == "ACCESS_REVOKED" and report.usage.reads == 0
    assert not args["port"].calls and len(args["provider"].calls) == 2


async def test_resume_rejects_drift_and_corrupt_steps(tmp_path):
    args = task(tmp_path)
    await run(**args, steps=2)
    with pytest.raises(RuntimeFailure) as err:
        await run(**{**args, "rules": approved("other")})
    assert err.value.code == "REQUEST_CONFLICT"
    with closing(sqlite3.connect(args["state"])) as db:
        db.execute("UPDATE decision_steps SET data=x'00' WHERE position=0")
        db.commit()
    with pytest.raises(RuntimeFailure) as err:
        await run(**args)
    assert err.value.code == "CORRUPT_STEP"
    assert len(args["provider"].calls) == 2 and not args["port"].calls


async def test_no_competing_commands_or_partial_confirmation(tmp_path):
    args = task(tmp_path, "defect")
    pending = await run(**args, steps=6)
    assert pending.steps[-1].confirmation and pending.report is None
    work = SQLiteWork(args["state"])
    try:
        state = await work.get(KEY)
        assert state.cards[0].stage == "confirm" and not state.results
        with pytest.raises(RuntimeFailure) as err:
            await work.apply(
                KEY, Revision(command_id="side", expected_version=state.version, reason="alternate", cards=state.cards)
            )
        assert err.value.code == "JOURNAL_REQUIRED"
    finally:
        await work.aclose()
    assert (await run(**args)).report.verdict == "FAIL"


async def test_invalid_reply_does_not_leak_or_bypass_validation(tmp_path):
    class Invalid(Script):
        async def complete(self, prompt):
            response = await super().complete(prompt)
            return response.model_copy(
                update={"answer": '{"fact":"injected","fact":"members","action":"page","rule":"order-lines","refs":[]}'}
            )

    args = task(tmp_path, repairs=1)
    args["provider"] = Invalid()
    report = (await run(**args)).report
    assert not args["port"].calls
    assert report.reason == "REPAIR_LIMIT" and report.steps[-1].refusal.reason == "INVALID_DECISION"
    assert "injected" not in report.model_dump_json()


async def test_permission_is_checked_again_between_compile_and_dispatch(tmp_path, monkeypatch):
    args = task(tmp_path)
    active = True
    original = PythonReader.plan

    async def revoke(reader, action):
        nonlocal active
        result = await original(reader, action)
        active = False
        return result

    monkeypatch.setattr(PythonReader, "plan", revoke)
    result = await run(**args, enabled=lambda: active)
    assert not args["port"].calls
    assert result.report.reason == "ACCESS_REVOKED" and result.report.usage.reads == 0
