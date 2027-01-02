"""Concurrency tests use separate file handles and spawned interpreters on the same host."""

import asyncio
import multiprocessing
import sqlite3
from contextlib import closing

import pytest

from qa_runtime.adapters.sqlite_work import SQLiteWork
from qa_runtime.errors import RuntimeFailure
from qa_runtime.work import (
    Budget,
    Card,
    Claim,
    Complete,
    Decision,
    Dispatch,
    EnableWorkers,
    Key,
    Progress,
    Reconcile,
    Renew,
    Result,
    Revision,
    Revoke,
    Submission,
)

pytestmark = pytest.mark.anyio
KEY = Key(project="example", request_id="ticket")
ENTRY = Submission(
    key=KEY,
    task="Check order",
    source="brief",
    revision="v1",
    source_hash="a" * 64,
    inputs_hash="b" * 64,
    requirements=(),
)
A = Card(id="first", stage="review", title="First")
B = Card(id="second", stage="review", title="Second", depends_on=(A.id,))
C = Card(id="third", stage="review", title="Third")
COST = Budget(calls=1, tokens=30, reads=1)
TOTAL = Budget(calls=2, tokens=60, reads=2)
ZERO = Budget(calls=0, tokens=0, reads=0)
FACT = "f" * 64


def claim(worker, *, item=None, name=None):
    return Claim(command_id=name or worker, expected_version=1, worker=worker, seconds=10, reserve=COST, item=item)


async def seed(path, limit=TOTAL):
    work = SQLiteWork(path, clock=lambda: 100)
    await work.begin(ENTRY)
    await work.apply(KEY, Decision(cards=(A, B, C)))
    await work.apply(KEY, EnableWorkers(command_id="enable", expected_version=1, limit=limit, execution="run"))
    return work


async def fails(call, code):
    with pytest.raises(RuntimeFailure) as exc:
        await call
    assert exc.value.code == code


def compete(path, barrier, queue, name):
    work = SQLiteWork(path, clock=lambda: 100)
    barrier.wait(timeout=20)
    try:
        result = asyncio.run(work.apply(KEY, claim(name, item=A.id)))
    except RuntimeFailure as error:
        if error.code != "CARD_NOT_READY":
            raise
        result = asyncio.run(work.apply(KEY, claim(name, name="fallback")))
    queue.put((name, result.item))


async def test_process_race_and_independent_branch(tmp_path):
    work = await seed(tmp_path / "work.db")
    ctx = multiprocessing.get_context("spawn")
    queue, barrier = ctx.Queue(), ctx.Barrier(2)
    processes = [ctx.Process(target=compete, args=(work.path, barrier, queue, w)) for w in ("one", "two")]
    for p in processes:
        p.start()
    for p in processes:
        await asyncio.to_thread(p.join, 30)
        assert p.exitcode == 0
    assert {queue.get(timeout=3)[1] for _ in processes} == {A.id, C.id}
    queue.close()
    state = await work.get(KEY)
    assert state.available == ZERO and state.state(B.id) == "waiting"
    assert len(state.assignments) == 2 and {a.fence.worker for a in state.assignments} == {"one", "two"}


async def test_shared_budget_and_fences(tmp_path):
    work = await seed(tmp_path / "work.db", COST)
    results = await asyncio.gather(*(work.apply(KEY, claim(k, item=k)) for k in (A.id, C.id)), return_exceptions=True)
    assert [e.code for e in results if isinstance(e, RuntimeFailure)] == ["INSUFFICIENT_BUDGET"]
    grant = next(r.grant for r in results if not isinstance(r, RuntimeFailure))
    assert (await work.apply(KEY, claim(grant.fence.item, item=grant.fence.item))).grant == grant
    assert (await work.get(KEY)).available == ZERO
    await fails(
        work.apply(
            KEY,
            Progress(
                command_id="direct",
                expected_version=1,
                execution="run",
                results=(Result(card=grant.fence.item, fact=FACT),),
            ),
        ),
        "WORKER_FENCE_REQUIRED",
    )
    await work.apply(KEY, Revoke(command_id="revoke", fence=grant.fence))
    assert (await work.get(KEY)).available == COST
    other = (await work.apply(KEY, claim("four", item=grant.fence.item))).grant
    assert other.fence.generation == 2
    await fails(work.dispatch(KEY, Dispatch(command_id="late", fence=grant.fence)), "STALE_WORKER")
    await fails(work.apply(KEY, Complete(command_id="stale", fence=grant.fence, used=COST, fact=FACT)), "STALE_WORKER")
    forged = other.fence.model_copy(update={"worker": "wrong"})
    await fails(work.dispatch(KEY, Dispatch(command_id="wrong", fence=forged)), "STALE_WORKER")


async def test_renew_checkpoint_and_edit_independent_card(tmp_path):
    work = await seed(tmp_path / "work.db")
    grant = (await work.apply(KEY, claim("one"))).grant
    fence = grant.fence
    renew = Renew(command_id="extra", fence=fence, seconds=10)
    assert (await work.apply(KEY, renew)).grant.until == 120
    work.clock = lambda: 115
    assert (await work.apply(KEY, renew)).grant.until == 120
    dispatch = Dispatch(command_id="send", fence=fence)
    assert await work.dispatch(KEY, dispatch)
    assert not await work.dispatch(KEY, dispatch)
    await fails(work.dispatch(KEY, Dispatch(command_id="send2", fence=fence)), "ALREADY_DISPATCHED")
    await fails(
        work.apply(KEY, Revision(command_id="edit", expected_version=1, reason="replace", cards=(C,))), "ASSIGNED_CARD"
    )
    await work.apply(KEY, Revision(command_id="edit", expected_version=1, reason="replace", cards=(A, B)))
    with closing(sqlite3.connect(work.path, timeout=0)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.rollback()
    await fails(
        work.apply(KEY, Complete(command_id="excess", fence=fence, used=TOTAL, fact=FACT)), "INSUFFICIENT_BUDGET"
    )
    done = Complete(command_id="done", fence=fence, used=Budget(calls=1, reads=0, tokens=10), fact=FACT)
    assert (await work.apply(KEY, done)).version == 2
    assert not await work.dispatch(KEY, dispatch)
    assert (await work.apply(KEY, done)).version == 2
    state = await work.get(KEY)
    assert state.state(A.id) == "done" and state.state(B.id) == "ready"
    assert state.available == Budget(calls=1, reads=2, tokens=50)


@pytest.mark.parametrize("revoke", [False, True])
async def test_unknown_outcome_blocks_reassignment_and_refund(tmp_path, revoke):
    work = await seed(tmp_path / "work.db", COST)
    fence = (await work.apply(KEY, claim("first"))).grant.fence
    await work.dispatch(KEY, Dispatch(command_id="sent", fence=fence))
    if revoke:
        await work.apply(KEY, Revoke(command_id="revoke", fence=fence))
    restarted = SQLiteWork(work.path, clock=lambda: 110)
    await restarted.expire(KEY)
    await restarted.expire(KEY)
    state = await restarted.get(KEY)
    assert state.available == ZERO and state.state(A.id) == "unknown"
    await fails(restarted.apply(KEY, claim("two", item=A.id)), "RECONCILE_REQUIRED")
    await fails(restarted.apply(KEY, Complete(command_id="late", fence=fence, used=ZERO, fact=FACT)), "STALE_WORKER")
    assert [e.kind for e in await restarted.history(KEY)].count("unknown") == 1
    await restarted.apply(KEY, Reconcile(command_id="verified", fence=fence, used=ZERO, evidence="c" * 64))
    assert (await restarted.apply(KEY, claim("two", item=A.id))).grant.fence.generation == 2


async def test_expired_unstarted_can_be_reissued(tmp_path):
    work = await seed(tmp_path / "work.db", COST)
    first = (await work.apply(KEY, claim("one"))).grant
    work.clock = lambda: 110
    await fails(work.apply(KEY, Renew(command_id="renew", fence=first.fence, seconds=30)), "STALE_WORKER")
    second = (await work.apply(KEY, claim("two"))).grant
    assert second.fence.item == first.fence.item and second.fence.generation == 2
    assert (await work.get(KEY)).available == ZERO
