import asyncio
import sqlite3
from contextlib import closing

import pytest

from qa_runtime.adapters.sqlite_work import SQLiteWork
from qa_runtime.errors import RuntimeFailure
from qa_runtime.work import Card, Decision, Finding, Key, Progress, Requirement, Result, Revision, Submission

pytestmark = pytest.mark.anyio
KEY = Key(project="support", request_id="ticket")
ENTRY = Submission(
    key=KEY,
    task="Resolve delivery",
    source="mail",
    revision="r1",
    source_hash="a" * 64,
    inputs_hash="b" * 64,
    requirements=(Requirement(id="route", source="note", revision="r2"),),
)
A = Card(id="lookup", stage="triage", title="Review note", requirements=("route",))
B = Card(id="trace", stage="research", title="Locate parcel", depends_on=("lookup",))
PLAN = Decision(cards=(A, B), proposal=b"prepared")
FACT = "c" * 64


@pytest.fixture
def store(tmp_path):
    return SQLiteWork(tmp_path / "work.db")


async def fails(call, code):
    with pytest.raises(RuntimeFailure) as exc:
        await call
    assert exc.value.code == code


async def test_single_dispatch_and_scoped_retries(store):
    results = await asyncio.gather(*(SQLiteWork(store.path).begin(ENTRY) for _ in range(8)))
    assert sum(new for _, new in results) == 1
    assert len({s.attempt for s, _ in results}) == 1
    assert store.path.stat().st_mode & 0o077 == 0
    await fails(store.begin(ENTRY.model_copy(update={"revision": "r3"})), "REQUEST_CONFLICT")
    other = KEY.model_copy(update={"project": "other"})
    await fails(store.get(other), "TASK_NOT_FOUND")
    assert (await store.begin(ENTRY.model_copy(update={"key": other})))[1]
    await store.apply(KEY, Decision(reason="unavailable"))
    current, fresh = await store.begin(ENTRY)
    assert current.reason == "unavailable" and not fresh
    assert (await store.get(other)).status == "planning"
    assert [e.kind for e in await store.history(KEY)] == ["accepted", "declined"]
    await fails(store.apply(KEY, PLAN), "COMMAND_CONFLICT")
    await store.aclose()


async def test_crash_before_receipt_rolls_back_all_changes(store):
    first, _ = await store.begin(ENTRY)
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON commands
                      BEGIN SELECT RAISE(ABORT,'simulated interruption'); END""")
        await fails(store.apply(KEY, PLAN), "WORK_CONFLICT")
        assert await store.get(KEY) == first
        assert await store.proposal(KEY) is None
        assert len(await store.history(KEY)) == 1
        await fails(store.plan(KEY, 1), "PLAN_NOT_FOUND")
        db.execute("DROP TRIGGER interrupt")
    receipt = await store.apply(KEY, PLAN)
    assert receipt == await SQLiteWork(store.path).apply(KEY, PLAN)
    assert await store.proposal(KEY) == b"prepared"
    assert len(await store.history(KEY)) == 2


async def test_revision_history_and_graph_invariants(store):
    await store.begin(ENTRY)
    await store.apply(KEY, PLAN)
    change = Revision(command_id="edit", expected_version=1, reason="simplify", cards=(A,))
    for cards, code in [
        ((A, A), "INVALID_CARDS"),
        ((B,), "UNKNOWN_CARD"),
        ((A.model_copy(update={"depends_on": ("trace",)}), B), "CYCLIC_PLAN"),
        ((A.model_copy(update={"parent": "lookup"}),), "CYCLIC_PLAN"),
        ((A.model_copy(update={"requirements": ()}),), "REQUIREMENTS_CHANGED"),
        ((A.model_copy(update={"origin": FACT}),), "UNVERIFIED_ORIGIN"),
    ]:
        await fails(store.apply(KEY, change.model_copy(update={"cards": cards})), code)
    receipt = await store.apply(KEY, change)
    assert receipt.version == 2
    assert await store.plan(KEY, 1) == (A, B) and await store.plan(KEY, 2) == (A,)
    assert receipt == await store.apply(KEY, change)
    await fails(store.apply(KEY, change.model_copy(update={"reason": "other"})), "COMMAND_CONFLICT")
    await fails(store.apply(KEY, change.model_copy(update={"command_id": "late"})), "STALE_PLAN")
    assert len(await store.history(KEY)) == 3


async def test_fact_scoped_followup_and_dependencies(store):
    await store.begin(ENTRY)
    await store.apply(KEY, PLAN)
    follow = Finding(command_id="new", expected_version=1, parent=A.id, fact=FACT, title="Check postcode")
    await fails(store.apply(KEY, follow), "UNVERIFIED_ORIGIN")
    finish = Progress(command_id="done", expected_version=1, execution="run", results=(Result(card=A.id, fact=FACT),))
    assert (await store.get(KEY)).state(B.id) == "waiting"
    await fails(
        store.apply(KEY, finish.model_copy(update={"results": (Result(card=B.id, fact=FACT),)})), "CARD_NOT_READY"
    )
    await store.apply(KEY, finish)
    first = await store.apply(KEY, follow)
    assert first == await store.apply(KEY, follow)
    assert first == await store.apply(KEY, follow.model_copy(update={"command_id": "duplicate"}))
    state = await store.get(KEY)
    assert state.state(A.id) == "done" and state.state(B.id) == "ready"
    assert len(state.cards) == 3 and state.version == 2 and len(await store.history(KEY)) == 4
    child = state.cards[-1]
    assert (child.id, child.parent, child.origin) == (first.item, A.id, FACT)
    await fails(
        store.apply(KEY, Revision(command_id="lose", expected_version=2, reason="replace", cards=(A,))),
        "PROTECTED_CARD",
    )


async def test_store_refuses_other_formats_and_public_files(store):
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("CREATE TABLE unrelated(id)")
    store.path.chmod(0o644)
    await fails(store.begin(ENTRY), "PRIVATE_STORE_REQUIRED")
    store.path.chmod(0o600)
    await fails(store.begin(ENTRY), "UNSUPPORTED_WORK_STORE")
