import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing

import pytest

from qa_runtime.adapters.board import Board
from qa_runtime.adapters.sqlite_work import _SCHEMA, SQLiteWork
from qa_runtime.errors import RuntimeFailure
from qa_runtime.work import Budget, Card, Claim, Decision, EnableWorkers, Key, Progress, Result, Submission

pytestmark = pytest.mark.anyio
COST = Budget(calls=1, tokens=150, reads=1)
PRIVATE = "PRIVATE_MARKER"


async def create(db, name="test", project="east"):
    key = Key(project=project, request_id=name)
    await db.begin(
        Submission(
            key=key,
            task=PRIVATE,
            source="order",
            revision="v1",
            source_hash="a" * 64,
            inputs_hash="b" * 64,
            requirements=(),
        )
    )
    await db.apply(key, Decision(cards=(Card(id="look", stage="observe", title=PRIVATE),), proposal=PRIVATE.encode()))
    return key


async def cli(path, *args, code=0):
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "qa_cli.app",
        "work",
        *args,
        "--output",
        "json",
        env={**os.environ, "QA_CLI_WORK_STORE": str(path), "QA_CLI_WORK_PROJECT": "east"},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    data, err = await proc.communicate()
    assert proc.returncode == code, (data, err)
    assert PRIVATE.encode() not in data and str(path).encode() not in data
    message = json.loads(data)
    assert message["schema_version"] == "1.0" and message["exit_code"] == code
    return message["result"] if not code else message["error"]


async def test_python_and_cli_see_same_snapshot_after_disconnect(tmp_path):
    db = SQLiteWork(tmp_path / "work.db")
    board = Board(db.path, project="east")
    key = await create(db)
    start = await board.snapshot()
    assert await cli(db.path, "board") == start.model_dump(mode="json", exclude_none=True)
    await create(db, "foreign", "west")
    await db.apply(key, EnableWorkers(command_id="enable", expected_version=1, execution="run", limit=COST))
    claim = await db.apply(
        key, Claim(command_id="internal_key", worker="observer", seconds=300, expected_version=1, reserve=COST)
    )
    await create(db, "new")
    page = await cli(db.path, "events", "--after", start.cursor, "--limit", "1")
    assert page["more"] and [e["kind"] for e in page["events"]] == ["workers_enabled"]
    cursor = page["cursor"]
    tail = await board.events(after=cursor)
    assert not tail.more and [e.kind for e in tail.events] == ["reserved", "accepted", "planned"]
    assert not (await board.events(after=tail.cursor)).events
    assert (await board.snapshot()).cursor == tail.cursor
    view = await board.task(key.request_id)
    assert await cli(db.path, "show", "test") == view.model_dump(mode="json", exclude_none=True)
    history = await cli(db.path, "history", "test")
    assert history == (await board.events(request_id="test")).model_dump(mode="json", exclude_none=True)
    assert view.tasks[0].cards[0].worker == "observer"
    for secret in (claim.grant.fence.attempt, "internal_key", "foreign", PRIVATE):
        assert secret not in json.dumps(history) + view.model_dump_json() + tail.model_dump_json()
    assert (await cli(db.path, "show", "foreign", code=7))["code"] == "TASK_NOT_FOUND"
    assert (await cli(db.path, "board", "--state", str(db.path), code=2))["code"] == "UNKNOWN_OPTION"


async def test_cursor_fallback_and_snapshot_paging(tmp_path):
    db = SQLiteWork(tmp_path / "work.db")
    await create(db, "second")
    other = await create(db, "outside", "west")
    await create(db, "first")
    board = Board(db.path, project="east")
    initial = await board.snapshot(limit=1)
    assert initial.next_request == "first"
    west = await Board(db.path, project=other.project).snapshot()
    for invalid in [west.cursor, "unavailable"]:
        reset = await board.events(after=invalid)
        assert reset.reset == await board.snapshot() and not reset.events
        assert "outside" not in reset.model_dump_json()
    await create(db, "invisible", "west")
    last = await board.snapshot(limit=1, after_request=initial.next_request, at=initial.cursor)
    assert [t.request_id for t in last.tasks] == ["second"] and last.cursor == initial.cursor
    await create(db, "added")
    with pytest.raises(RuntimeFailure) as exc:
        await board.snapshot(limit=1, after_request=initial.next_request, at=initial.cursor)
    assert exc.value.code == "REFRESH_BOARD"
    with pytest.raises(RuntimeFailure):
        await board.events(request_id="outside")
    await board.aclose()


async def test_explicit_upgrade_preserves_old_events_and_receipts(tmp_path):
    path = tmp_path / "v1.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(_SCHEMA)
        db.execute("INSERT INTO tasks VALUES(1,'east','old','private','brief','v1',?,?,0,NULL)", ("a" * 64, "b" * 64))
        db.execute("INSERT INTO planning_attempts VALUES(1,'attempt','planning',NULL,NULL,NULL)")
        db.execute("INSERT INTO events(task,version,kind,command_id) VALUES(1,0,'accepted','submit')")
        db.commit()
    path.chmod(0o600)
    original = path.read_bytes()
    work = SQLiteWork(path)
    board = Board(path, project="east")
    with pytest.raises(RuntimeFailure) as exc:
        await board.snapshot()
    assert exc.value.code == "WORK_UPGRADE_REQUIRED" and original == path.read_bytes()
    await work.upgrade()
    start = await board.events()
    assert len(start.events) == 1
    await work.upgrade()
    assert start == await board.events()
    key = Key(project="east", request_id="old")
    decision = Decision(cards=(Card(id="look", stage="observe", title="Read"),))
    assert await work.apply(key, decision) == await work.apply(key, decision)
    await work.apply(
        key,
        Progress(command_id="ok", expected_version=1, execution="run", results=(Result(card="look", fact="e" * 64),)),
    )
    assert [e.kind for e in (await board.events(after=start.cursor)).events] == ["planned", "recorded"]
    assert (await board.task("old")).tasks[0].cards[0].state == "done"
