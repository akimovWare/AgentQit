"""Transactional work ledger. One trusted host scope per separate private database."""

import asyncio
import json
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from qa_runtime.adapters import workers
from qa_runtime.work import (
    Card,
    Claim,
    Complete,
    Decision,
    Dispatch,
    EnableWorkers,
    Finding,
    Grant,
    Key,
    Progress,
    Receipt,
    Reconcile,
    Record,
    Renew,
    Requirement,
    Result,
    Revision,
    Revoke,
    Settle,
    Submission,
    WorkState,
    blocked,
    validate_plan,
)

_SCHEMA = """
CREATE TABLE tasks(
 id INTEGER PRIMARY KEY, project TEXT NOT NULL, request_id TEXT NOT NULL, task TEXT NOT NULL,
 source TEXT NOT NULL, revision TEXT NOT NULL, source_hash TEXT NOT NULL, inputs_hash TEXT NOT NULL,
 version INTEGER NOT NULL DEFAULT 0, execution TEXT, UNIQUE(project,request_id)
);
CREATE TABLE requirements(
 task INTEGER REFERENCES tasks, name TEXT, source TEXT, revision TEXT, PRIMARY KEY(task,name)
);
CREATE TABLE planning_attempts(
 task INTEGER PRIMARY KEY REFERENCES tasks, attempt TEXT NOT NULL UNIQUE, status TEXT NOT NULL,
 reason TEXT, proposal BLOB, checksum TEXT
);
CREATE TABLE events(
 sequence INTEGER PRIMARY KEY, task INTEGER REFERENCES tasks, version INTEGER NOT NULL,
 kind TEXT NOT NULL, command_id TEXT NOT NULL, item TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX task_events ON events(task,sequence);
CREATE TABLE commands(
 task INTEGER REFERENCES tasks, command_id TEXT, input_hash TEXT NOT NULL,
 sequence INTEGER REFERENCES events, PRIMARY KEY(task,command_id)
);
CREATE TABLE plan_revisions(
 task INTEGER REFERENCES tasks, version INTEGER, reason TEXT NOT NULL, PRIMARY KEY(task,version)
);
CREATE TABLE cards(
 task INTEGER, version INTEGER, name TEXT, stage TEXT, title TEXT, parent TEXT, origin TEXT,
 PRIMARY KEY(task,version,name), UNIQUE(task,version,origin),
 FOREIGN KEY(task,version) REFERENCES plan_revisions
);
CREATE TABLE dependencies(
 task INTEGER, version INTEGER, name TEXT, prerequisite TEXT,
 PRIMARY KEY(task,version,name,prerequisite), FOREIGN KEY(task,version,name) REFERENCES cards,
 FOREIGN KEY(task,version,prerequisite) REFERENCES cards
);
CREATE TABLE links(
 task INTEGER, version INTEGER, name TEXT, requirement TEXT,
 PRIMARY KEY(task,version,name,requirement), FOREIGN KEY(task,version,name) REFERENCES cards,
 FOREIGN KEY(task,requirement) REFERENCES requirements
);
CREATE TABLE results(task INTEGER REFERENCES tasks, name TEXT, fact TEXT, PRIMARY KEY(task,name), UNIQUE(task,fact));
PRAGMA application_id=1095849777;
PRAGMA user_version=1;
"""


type Command = Decision | Revision | Finding | Progress | EnableWorkers | Claim | Complete | Renew | Revoke | Reconcile


def _fingerprint(command: Record) -> str:
    data = command.model_dump(mode="json", exclude={"proposal"})
    if isinstance(command, Decision) and command.proposal is not None:
        data["proposal"] = sha256(command.proposal).hexdigest()
    return sha256(json.dumps([type(command).__name__, data], sort_keys=True).encode()).hexdigest()


def _task(db, key):
    row = db.execute("SELECT * FROM tasks WHERE project=? AND request_id=?", (key.project, key.request_id)).fetchone()
    if row is None:
        raise blocked("TASK_NOT_FOUND")
    return row


def _cards(db, task, version):
    if not db.execute("SELECT 1 FROM plan_revisions WHERE task=? AND version=?", (task, version)).fetchone():
        raise blocked("PLAN_NOT_FOUND")

    def links(query):
        groups = {}
        for name, ref in db.execute(query, (task, version)):
            groups.setdefault(name, []).append(ref)
        return groups

    deps = links("SELECT name,prerequisite FROM dependencies WHERE task=? AND version=? ORDER BY rowid")
    refs = links("SELECT name,requirement FROM links WHERE task=? AND version=? ORDER BY rowid")
    return tuple(
        Card(
            id=r["name"],
            stage=r["stage"],
            title=r["title"],
            parent=r["parent"],
            origin=r["origin"],
            depends_on=tuple(deps.get(r["name"], ())),
            requirements=tuple(refs.get(r["name"], ())),
        )
        for r in db.execute("SELECT * FROM cards WHERE task=? AND version=? ORDER BY rowid", (task, version))
    )


def _state(db, key):
    t = _task(db, key)
    task, version = t["id"], t["version"]
    reqs = tuple(
        Requirement(id=k, source=s, revision=v)
        for k, s, v in db.execute("SELECT name,source,revision FROM requirements WHERE task=? ORDER BY rowid", (task,))
    )
    submission = Submission(
        key=key,
        task=t["task"],
        source=t["source"],
        revision=t["revision"],
        source_hash=t["source_hash"],
        inputs_hash=t["inputs_hash"],
        requirements=reqs,
    )
    attempt, status, reason = db.execute(
        "SELECT attempt,status,reason FROM planning_attempts WHERE task=?", (task,)
    ).fetchone()
    results = tuple(
        Result(card=k, fact=f)
        for k, f in db.execute("SELECT name,fact FROM results WHERE task=? ORDER BY rowid", (task,))
    )
    available, assignments = workers.balances(db, task)
    return WorkState(
        available=available,
        assignments=assignments,
        submission=submission,
        attempt=attempt,
        status=status,
        reason=reason,
        execution=t["execution"],
        results=results,
        version=version,
        cards=_cards(db, task, version) if version else (),
    )


def _save_plan(db, task, state, cards, reason, finding=None):
    validate_plan(state, cards, finding=finding)
    v = state.version + 1
    db.execute("INSERT INTO plan_revisions VALUES (?,?,?)", (task, v, reason))
    db.executemany(
        "INSERT INTO cards VALUES (?,?,?,?,?,?,?)",
        [(task, v, c.id, c.stage, c.title, c.parent, c.origin) for c in cards],
    )
    db.executemany(
        "INSERT INTO dependencies VALUES (?,?,?,?)", [(task, v, c.id, ref) for c in cards for ref in c.depends_on]
    )
    db.executemany(
        "INSERT INTO links VALUES (?,?,?,?)", [(task, v, c.id, ref) for c in cards for ref in c.requirements]
    )
    db.execute("UPDATE tasks SET version=? WHERE id=?", (v, task))


def _receipt(r):
    return Receipt(
        grant=Grant.model_validate_json(r["grant_data"]) if r["grant_data"] else None,
        sequence=r["sequence"],
        version=r["version"],
        kind=r["kind"],
        command_id=r["command_id"],
        item=r["item"],
    )


def _event(db, task, command_id, kind, item=None, grant=None):
    row = db.execute(
        """INSERT INTO events(task,version,command_id,kind,item,anchor,grant_data)
                     SELECT id,version,?,?,?,?,? FROM tasks WHERE id=? RETURNING *""",
        (command_id, kind, item, uuid4().hex, grant.model_dump_json() if grant else None, task),
    ).fetchone()
    return _receipt(row)


def _apply(db, task, key, command, command_id, now):
    state = _state(db, key)
    if isinstance(command, Decision):
        if state.status != "planning" or (command.reason is None) != bool(command.cards):
            raise blocked("INVALID_DECISION")
        status = "declined" if command.reason else "planned"
        if command.cards:
            _save_plan(db, task, state, command.cards, "approved")
        checksum = sha256(command.proposal).hexdigest() if command.proposal is not None else None
        db.execute(
            "UPDATE planning_attempts SET status=?,reason=?,proposal=?,checksum=? WHERE task=?",
            (status, command.reason, command.proposal, checksum, task),
        )
        return _event(db, task, command_id, status)

    if state.status != "planned":
        raise blocked("PLAN_NOT_FOUND")
    if isinstance(command, (EnableWorkers, Claim, Renew, Dispatch, Revoke, Complete, Settle, Reconcile)):
        return workers.transition(db, task, state, command, now, _event)
    if isinstance(command, Finding):
        if Result(card=command.parent, fact=command.fact) not in state.results:
            raise blocked("UNVERIFIED_ORIGIN")
        previous = next((c for c in state.cards if c.origin == command.fact), None)
        if previous:
            if previous.title != command.title:
                raise blocked("FINDING_CONFLICT")
            return _receipt(
                db.execute(
                    "SELECT * FROM events WHERE task=? AND kind='finding' AND item=?", (task, previous.id)
                ).fetchone()
            )
    if state.version != command.expected_version:
        raise blocked("STALE_PLAN")
    if isinstance(command, Finding):
        child = Card(
            id="follow_" + command.fact,
            stage="investigate",
            title=command.title,
            parent=command.parent,
            origin=command.fact,
        )
        _save_plan(db, task, state, (*state.cards, child), "finding", child)
        return _event(db, task, command_id, "finding", child.id)
    if isinstance(command, Revision):
        _save_plan(db, task, state, command.cards, command.reason)
        return _event(db, task, command_id, "revised")
    if state.available is not None:
        raise blocked("WORKER_FENCE_REQUIRED")
    if state.execution and command.execution != state.execution:
        raise blocked("EXECUTION_CONFLICT")
    for result in command.results:
        if state.state(result.card) != "ready":
            raise blocked("CARD_NOT_READY")
    db.execute("UPDATE tasks SET execution=? WHERE id=?", (command.execution, task))
    db.executemany("INSERT INTO results VALUES (?,?,?)", [(task, r.card, r.fact) for r in command.results])
    return _event(db, task, command_id, "recorded" if command.results else "linked")


def _remember(db, task, command_id, stamp, receipt):
    db.execute("INSERT INTO commands VALUES (?,?,?,?)", (task, command_id, stamp, receipt.sequence))


def _begin(db, entry):
    if len(set(r.id for r in entry.requirements)) != len(entry.requirements):
        raise blocked("DUPLICATE_REQUIREMENT")
    key = entry.key
    row = db.execute(
        """INSERT INTO tasks(project,request_id,task,source,revision,source_hash,inputs_hash)
                   VALUES (?,?,?,?,?,?,?) ON CONFLICT(project,request_id) DO NOTHING RETURNING id""",
        (key.project, key.request_id, entry.task, entry.source, entry.revision, entry.source_hash, entry.inputs_hash),
    ).fetchone()
    if not row:
        current = _state(db, key)
        if current.submission != entry:
            raise blocked("REQUEST_CONFLICT")
        return current, False
    task = row[0]
    db.executemany(
        "INSERT INTO requirements VALUES (?,?,?,?)", [(task, r.id, r.source, r.revision) for r in entry.requirements]
    )
    db.execute("INSERT INTO planning_attempts(task,attempt,status) VALUES (?,?,'planning')", (task, uuid4().hex))
    _remember(db, task, "submit", _fingerprint(entry), _event(db, task, "submit", "accepted"))
    return _state(db, key), True


def _command(db, key, command, clock, *, journal=False):
    command_id = "decide" if isinstance(command, Decision) else command.command_id
    if not isinstance(command, Decision) and command_id in {"submit", "decide"}:
        raise blocked("RESERVED_COMMAND")
    task = _task(db, key)["id"]
    # A journal owns its claims and plan. Only revocation and accounting for
    # uncertain I/O may enter from the regular worker API.
    recovery = isinstance(command, Revoke) or (isinstance(command, Reconcile) and command.fact is None)
    if not journal and not recovery:
        if isinstance(command, Settle):
            raise blocked("INTERNAL_COMMAND")
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='decision_runs'").fetchone() and (
            db.execute("SELECT 1 FROM decision_runs WHERE task=?", (task,)).fetchone()
        ):
            raise blocked("JOURNAL_REQUIRED")
    stamp = _fingerprint(command)
    old = db.execute(
        """SELECT e.*,c.input_hash FROM commands c JOIN events e ON e.sequence=c.sequence
                   WHERE c.task=? AND c.command_id=?""",
        (task, command_id),
    ).fetchone()
    if old:
        if old["input_hash"] != stamp:
            raise blocked("COMMAND_CONFLICT")
        return _receipt(old), False
    now = int(clock())
    if isinstance(command, (Claim, Reconcile)):
        workers.expire(db, task, now, _event)
    receipt = _apply(db, task, key, command, command_id, now)
    _remember(db, task, command_id, stamp, receipt)
    return receipt, True


class SQLiteWork:
    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time):
        self.clock = clock
        self.path = path.expanduser()

    def _transaction[T](self, action: Callable[..., T], *args, create=False, write=False, upgrade=False) -> T:
        try:
            if create:
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.close(os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
            if self.path.is_symlink() or not self.path.is_file():
                raise blocked("TASK_NOT_FOUND")
            info = self.path.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise blocked("PRIVATE_STORE_REQUIRED")
            uri = self.path.resolve().as_uri() + ("?mode=rw" if create or write else "?mode=ro")
            with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=10)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN IMMEDIATE" if write or create else "BEGIN")
                schema = (
                    db.execute("PRAGMA application_id").fetchone()[0],
                    db.execute("PRAGMA user_version").fetchone()[0],
                )
                if create and schema == (0, 0) and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
                    scripts = _SCHEMA + workers.UPGRADE
                elif schema == (1095849777, 1):
                    if not upgrade:
                        raise blocked("WORK_UPGRADE_REQUIRED")
                    scripts = workers.UPGRADE
                elif schema == (1095849777, 2):
                    scripts = ""
                else:
                    raise blocked("UNSUPPORTED_WORK_STORE")
                for statement in scripts.split(";"):
                    if statement.strip():
                        db.execute(statement)

                result = action(db, *args)
                db.commit()
                return result
        except sqlite3.IntegrityError:
            raise blocked("WORK_CONFLICT") from None
        except (OSError, sqlite3.Error, ValidationError, TypeError, UnicodeError, OverflowError):
            raise blocked("WORK_STORE_ERROR") from None

    async def begin(self, entry: Submission) -> tuple[WorkState, bool]:
        """Only the transaction inserting the attempt may dispatch a planner."""
        return await asyncio.to_thread(self._transaction, _begin, entry, create=True)

    async def upgrade(self) -> None:
        """Explicitly upgrade a stopped private v1 ledger, leaving the cycle store alone."""
        await asyncio.to_thread(self._transaction, lambda db: None, write=True, upgrade=True)

    async def apply(self, key: Key, command: Command) -> Receipt:
        if isinstance(command, Dispatch):
            raise blocked("USE_DISPATCH")
        receipt, _ = await asyncio.to_thread(self._transaction, _command, key, command, self.clock, write=True)
        return receipt

    async def dispatch(self, key: Key, command: Dispatch) -> bool:
        """Only a new transition may issue an external call. A replay always returns False."""
        if not isinstance(command, Dispatch):
            raise blocked("INVALID_DISPATCH")
        _, fresh = await asyncio.to_thread(self._transaction, _command, key, command, self.clock, write=True)
        return fresh

    async def expire(self, key: Key) -> None:
        def sweep(db):
            workers.expire(db, _task(db, key)["id"], int(self.clock()), _event)

        await asyncio.to_thread(self._transaction, sweep, write=True)

    async def get(self, key: Key) -> WorkState:
        return await asyncio.to_thread(self._transaction, _state, key)

    async def proposal(self, key: Key) -> bytes | None:
        def read(db):
            blob, checksum = db.execute(
                "SELECT proposal,checksum FROM planning_attempts WHERE task=?", (_task(db, key)["id"],)
            ).fetchone()
            if (sha256(blob).hexdigest() if blob is not None else None) != checksum:
                raise blocked("CORRUPT_PROPOSAL")
            return blob

        return await asyncio.to_thread(self._transaction, read)

    async def plan(self, key: Key, version: int) -> tuple[Card, ...]:
        def read(db):
            return _cards(db, _task(db, key)["id"], version)

        return await asyncio.to_thread(self._transaction, read)

    async def history(self, key: Key) -> tuple[Receipt, ...]:
        def read(db):
            return tuple(
                _receipt(row)
                for row in db.execute("SELECT * FROM events WHERE task=? ORDER BY sequence", (_task(db, key)["id"],))
            )

        return await asyncio.to_thread(self._transaction, read)

    async def aclose(self) -> None:
        """Connections close after every transaction, including rollbacks."""
