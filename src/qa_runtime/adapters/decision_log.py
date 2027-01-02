"""Opt-in, append-only decision journal in the same transactions as work and metering."""

import asyncio
from hashlib import sha256
from uuid import uuid4

from qa_runtime.adapters.sqlite_work import SQLiteWork, _begin, _command, _event, _state, _task
from qa_runtime.decisions import Checkpoint, Step
from qa_runtime.work import (
    Budget,
    Card,
    Claim,
    Decision,
    Dispatch,
    EnableWorkers,
    Fence,
    Key,
    Result,
    Revision,
    Settle,
    Submission,
    blocked,
)


def _load(db, key):
    task = _task(db, key)["id"]
    row = db.execute("SELECT * FROM decision_runs WHERE task=?", (task,)).fetchone()
    if row is None:
        raise blocked("REQUEST_CONFLICT")
    state = _state(db, key)
    if state.version != row["version"] or state.execution != row["execution"] or state.available is None:
        raise blocked("STALE_PLAN")
    steps = []
    for position, data, checksum in db.execute(
        "SELECT position,data,checksum FROM decision_steps WHERE task=? ORDER BY position", (task,)
    ):
        if position != len(steps) or sha256(data).hexdigest() != checksum:
            raise blocked("CORRUPT_STEP")
        steps.append(Step.model_validate_json(data))
    terminal = row["report"]
    if row["position"] != len(steps) or (sha256(terminal).hexdigest() if terminal else None) != row["checksum"]:
        raise blocked("CORRUPT_STEP")
    pending = state.assignments[0].phase if state.assignments else None
    return Checkpoint(
        steps=tuple(steps), version=state.version, available=state.available, finished=terminal, pending=pending
    )


class DecisionLog(SQLiteWork):
    """One serialized decision stream per task. Do not hold the SQLite lock across an external call."""

    async def start(self, entry: Submission, limit: Budget) -> Checkpoint:
        def start(db):
            db.execute("""CREATE TABLE IF NOT EXISTS decision_runs(
                task INTEGER PRIMARY KEY REFERENCES tasks, execution TEXT NOT NULL, version INTEGER NOT NULL,
                position INTEGER NOT NULL, report BLOB, checksum TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS decision_steps(
                task INTEGER REFERENCES decision_runs, position INTEGER NOT NULL, attempt TEXT UNIQUE NOT NULL,
                data BLOB NOT NULL, checksum TEXT NOT NULL, PRIMARY KEY(task,position))""")
            state, new = _begin(db, entry)
            if new:
                cards = tuple(Card(id=r.id, stage="plan", title=r.id, requirements=(r.id,)) for r in entry.requirements)
                _command(db, entry.key, Decision(cards=cards), self.clock, journal=True)
                pool = EnableWorkers(command_id="enable", expected_version=1, execution=state.attempt, limit=limit)
                _command(db, entry.key, pool, self.clock, journal=True)
                db.execute(
                    "INSERT INTO decision_runs(task,execution,version,position) VALUES(?,?,1,0)",
                    (_task(db, entry.key)["id"], state.attempt),
                )
            return _load(db, entry.key)

        return await asyncio.to_thread(self._transaction, start, create=True)

    async def reserve(
        self, key: Key, previous: Checkpoint, *, item: str, budget: Budget, seconds: int, basis: str
    ) -> Fence:
        def claim(db):
            current = _load(db, key)
            if current != previous or current.finished or current.pending:
                raise blocked("STALE_STEP")
            command = Claim(
                command_id=uuid4().hex,
                expected_version=previous.version,
                item=item,
                worker="host",
                seconds=seconds,
                reserve=budget,
            )
            receipt, _ = _command(db, key, command, self.clock, journal=True)
            fence = receipt.grant.fence
            dispatch = Dispatch(command_id=uuid4().hex, fence=fence, context_hash=basis)
            _, fresh = _command(db, key, dispatch, self.clock, journal=True)
            if not fresh:
                raise blocked("ALREADY_DISPATCHED")
            return fence

        return await asyncio.to_thread(self._transaction, claim, write=True)

    async def append(self, key: Key, previous: Checkpoint, fence: Fence, step: Step) -> Checkpoint:
        def save(db):
            current = _load(db, key)
            if current.finished or current.steps != previous.steps or current.version != previous.version:
                raise blocked("STALE_STEP")
            task = _task(db, key)["id"]
            position = len(current.steps)
            raw = step.model_dump_json().encode()
            _command(db, key, Settle(command_id=uuid4().hex, fence=fence, used=step.used), self.clock, journal=True)
            db.execute(
                "INSERT INTO decision_steps VALUES(?,?,?,?,?)",
                (task, position, fence.attempt, raw, sha256(raw).hexdigest()),
            )
            version = current.version
            choice = step.reply.choice if step.reply and not step.refusal and not step.stop else None
            if choice and choice.action != "finish":
                stage = "confirm" if step.confirmation else "observe"
                cards = tuple(
                    c.model_copy(update={"stage": stage, "title": choice.action}) if c.id == choice.fact else c
                    for c in _state(db, key).cards
                )
                revision = Revision(
                    command_id=uuid4().hex,
                    expected_version=version,
                    cards=cards,
                    reason="repair" if previous.steps and previous.steps[-1].refusal else "selection",
                )
                receipt, _ = _command(db, key, revision, self.clock, journal=True)
                version = receipt.version
            db.execute("UPDATE decision_runs SET position=?,version=? WHERE task=?", (position + 1, version, task))
            kind = "observed" if step.observation else "refused" if step.refusal else "decided"
            item = step.refusal.fact if step.refusal else choice.fact if choice else fence.item
            _event(db, task, uuid4().hex, kind, item)
            return _load(db, key)

        return await asyncio.to_thread(self._transaction, save, write=True)

    async def publish(
        self, key: Key, previous: Checkpoint, report: bytes, results: tuple[Result, ...], reason: str
    ) -> Checkpoint:
        def close(db):
            current = _load(db, key)
            if current.finished:
                return current
            if current != previous or current.pending:
                raise blocked("STALE_STEP")
            task = _task(db, key)["id"]
            state = _state(db, key)
            if any(state.state(r.card) != "ready" for r in results):
                raise blocked("STALE_PLAN")
            db.executemany("INSERT INTO results VALUES(?,?,?)", [(task, r.card, r.fact) for r in results])
            db.execute(
                "UPDATE decision_runs SET report=?,checksum=? WHERE task=?", (report, sha256(report).hexdigest(), task)
            )
            _event(db, task, uuid4().hex, reason)
            _event(db, task, uuid4().hex, "published")
            return _load(db, key)

        return await asyncio.to_thread(self._transaction, close, write=True)
