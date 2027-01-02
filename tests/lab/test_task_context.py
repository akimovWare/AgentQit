import json
from unittest.mock import AsyncMock

import pytest

from examples.autonomous.obligations import SETTINGS, TASK, Script, approved, catalog, read, review
from qa_autonomous.adapters.context import brief_worker, task_context
from qa_autonomous.adapters.tasks import ledger, run_task
from qa_autonomous.core.state import after
from qa_autonomous.feature.context import ContextPolicy, project_context
from qa_autonomous.feature.obligations import ProjectPolicy
from qa_autonomous.sdk.messages import digest
from qa_runtime.errors import RuntimeFailure
from qa_runtime.security import SecretRedactor
from qa_runtime.work import Budget, Claim, EnableWorkers, Finding, Key, Revoke

pytestmark = pytest.mark.anyio
KEY = Key(project="warehouse", request_id="trial")
SCOPE = ContextPolicy(
    project="warehouse",
    role="reviewer",
    build="v1",
    subject="sample",
    sources=("rule",),
    signals=("status", "free", "onhand"),
    include_questions=False,
    max_units=4096,
)


@pytest.fixture
async def trial(tmp_path):
    registry = catalog()
    path = tmp_path / "state.db"
    run = await run_task(
        TASK,
        policy=ProjectPolicy.load(SETTINGS),
        registry=registry,
        profile=approved(registry),
        request_id=KEY.request_id,
        state=path,
        provider=Script(),
        reader=read,
        auditor=review,
    )
    return path, run


async def test_packet_is_task_scoped_and_full_audit_remains_private(trial):
    path, run = trial
    turn = await task_context(path, request_id="trial", item="free", policy=SCOPE)
    packet = json.loads(turn.window.data)
    assert packet["signals"] == ["free"] and packet["card"]["id"] == "free"
    assert [f["signal"] for f in packet["facts"]] == ["free"]
    assert set(packet["fields"].values()) == {11}
    assert set(packet["fields"]) == {digest(s) for s in run.cycle.samples if s.ticket.binding.capability == "free"}
    assert packet["remaining"]["reads"] == run.cycle.request.max_reads - run.cycle.reads
    assert packet["remaining"]["planning_calls"] == 0 and packet["remaining"]["planning_tokens"] == 48000
    assert packet["rules"][0]["revision"] == "v1"
    assert packet.pop("rules")[0]["text"] == run.cycle.profile.feature.sources[0].excerpt
    assert not any(
        w in json.dumps(packet) for w in ["stock.onhand", "EXPIRED", "expected", "attempt", "recording", TASK]
    )
    assert turn.audit.verdict == "FAIL" and len(turn.audit.checks) == 3
    assert turn.fingerprint == digest(turn.window.data)


async def test_omitted_values_preserve_references_gaps_and_audit(trial):
    path, run = trial

    async def turn(limit):
        return await task_context(
            path,
            request_id="trial",
            item="onhand",
            policy=SCOPE.model_copy(update={"max_units": limit}),
            count_tokens=lambda data: 10 + len(json.loads(data)["fields"]),
        )

    full = await turn(12)
    partial = await turn(11)
    tiny = await turn(9)
    assert full.window.units == 12 and not full.gaps
    packet = json.loads(partial.window.data)
    assert len(packet["facts"]) == 2 and len(packet["fields"]) == 1
    omitted = next(f["ref"] for f in packet["facts"] if f.get("gap") == "CONTEXT_TRUNCATED")
    assert partial.window.omitted == (omitted,) and partial.gaps[0].ref == omitted
    assert tiny.window.data is None and tiny.gaps[-1].reason == "REQUIRED_CONTEXT_TOO_LARGE"
    assert all(t.audit.verdict == "FAIL" and len(t.audit.checks) == 3 for t in [tiny, partial, full])
    assert run.cycle.snapshot()["verdict"] == "FAIL"


async def test_redaction_no_unauthorized_signals_invalid_pins_and_stale_evidence(trial):
    path, run = trial
    redactor = SecretRedactor()
    redactor.register("EXPIRED")
    redactor.register("expired holds")
    safe = await task_context(path, request_id="trial", item="status", policy=SCOPE, redactor=redactor)
    assert "EXPIRED" not in safe.window.data and "expired holds" not in safe.window.data
    assert safe.gaps[0].reason == "FIELD_WITHHELD"
    restricted = await task_context(
        path, request_id="trial", item="free", policy=SCOPE.model_copy(update={"signals": ()})
    )
    assert not json.loads(restricted.window.data)["facts"] and restricted.gaps[0].reason == "FIELD_WITHHELD"
    for changes in [{"build": "next"}, {"subject": "other"}, {"sources": ()}, {"project": "other"}]:
        with pytest.raises(RuntimeFailure):
            await task_context(path, request_id="trial", item="status", policy=SCOPE.model_copy(update=changes))
    old = project_context(
        run.work,
        run.cycle,
        run.proposal,
        SCOPE,
        item="free",
        now=after(run.cycle.at, 360),
        fence=None,
        redactor=SecretRedactor(),
        counter=None,
    )
    assert not json.loads(old.window.data)["fields"] and old.gaps[0].reason == "NO_CURRENT_EVIDENCE"
    with pytest.raises(RuntimeFailure) as exc:
        await task_context(path, request_id="trial", item="free", policy=SCOPE, count_tokens=lambda _: False)
    assert exc.value.code == "TOKEN_COUNT_FAILED"


async def test_one_delivery_follows_origin_and_reserves_before_io(trial):
    path, run = trial
    work = ledger(path)
    result = next(r for r in run.work.results if r.card == "onhand")
    child = await work.apply(
        KEY,
        Finding(
            command_id="check", expected_version=1, parent=result.card, fact=result.fact, title="Host-only raw title"
        ),
    )
    limit = Budget(calls=2, tokens=8000, reads=1)
    reserve = Budget(calls=1, tokens=4000, reads=0)
    await work.apply(KEY, EnableWorkers(command_id="pool", expected_version=2, execution=run.cycle.run_id, limit=limit))
    grant = (
        await work.apply(
            KEY,
            Claim(
                command_id="assign", expected_version=2, item=child.item, worker="second", seconds=60, reserve=reserve
            ),
        )
    ).grant
    with pytest.raises(RuntimeFailure):
        await task_context(path, request_id="trial", item=child.item, policy=SCOPE)
    receiver = AsyncMock(return_value="received")

    async def deliver(scope):
        return await brief_worker(
            path, request_id="trial", policy=scope, fence=grant.fence, command_id="send", receive=receiver
        )

    with pytest.raises(RuntimeFailure) as exc:
        await deliver(SCOPE.model_copy(update={"max_units": 20}))
    assert exc.value.code == "CONTEXT_LIMIT" and not receiver.await_count
    assert (await work.get(KEY)).state(child.item) == "reserved"
    assert await deliver(SCOPE) == "received"
    data = receiver.await_args.args[0]
    packet = json.loads(data)
    assert packet["reserved"] == reserve.model_dump() and packet["unreserved"] == limit.subtract(reserve).model_dump()
    assert packet["card"]["parent"] == result.card and "Host-only" not in data
    assert [f["ref"] for f in packet["facts"] if f["origin"]] == [result.fact]
    assert (await work.get(KEY)).state(child.item) == "sent"
    with pytest.raises(RuntimeFailure):
        await deliver(SCOPE)
    await work.apply(KEY, Revoke(command_id="cancel", fence=grant.fence))
    with pytest.raises(RuntimeFailure):
        await deliver(SCOPE)
    receiver.assert_awaited_once()
