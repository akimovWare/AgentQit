"""Worker transitions run inside the ledger's existing short command transaction."""

from uuid import uuid4

from qa_runtime.work import (
    Assignment,
    Budget,
    Claim,
    Complete,
    Dispatch,
    EnableWorkers,
    Fence,
    Grant,
    Reconcile,
    Renew,
    Revoke,
    Settle,
    WorkState,
    blocked,
)

UPGRADE = """
ALTER TABLE events ADD COLUMN anchor TEXT;
ALTER TABLE events ADD COLUMN grant_data TEXT;
UPDATE events SET anchor=lower(hex(randomblob(16)));
CREATE UNIQUE INDEX event_anchors ON events(anchor);
CREATE INDEX project_tasks ON tasks(project,id);
CREATE TABLE pools(
 task INTEGER PRIMARY KEY REFERENCES tasks, ceiling TEXT NOT NULL, available TEXT NOT NULL
);
CREATE TABLE assignments(
 task INTEGER REFERENCES tasks, item TEXT NOT NULL, generation INTEGER NOT NULL, worker TEXT NOT NULL,
 attempt TEXT NOT NULL UNIQUE, until INTEGER NOT NULL, phase TEXT NOT NULL, reserved TEXT NOT NULL,
 used TEXT, reconciliation TEXT, PRIMARY KEY(task,item,generation)
);
CREATE UNIQUE INDEX active_assignment ON assignments(task,item) WHERE phase IN ('reserved','sent','unknown');
CREATE INDEX deadlines ON assignments(task,phase,until);
PRAGMA user_version=2;
"""


def balances(db, task: int) -> tuple[Budget | None, tuple[Assignment, ...]]:
    row = db.execute("SELECT available FROM pools WHERE task=?", (task,)).fetchone()
    if not row:
        return None, ()
    rows = db.execute(
        """SELECT * FROM assignments WHERE task=? AND phase IN ('reserved','sent','unknown')
                       ORDER BY item""",
        (task,),
    )
    return Budget.model_validate_json(row[0]), tuple(
        Assignment(
            fence=Fence(item=r["item"], worker=r["worker"], generation=r["generation"], attempt=r["attempt"]),
            until=r["until"],
            phase=r["phase"],
            reserve=Budget.model_validate_json(r["reserved"]),
        )
        for r in rows
    )


def _refund(db, task, reserved, used):
    credit = reserved.subtract(used)
    available = db.execute("SELECT available FROM pools WHERE task=?", (task,)).fetchone()[0]
    balance = Budget.model_validate_json(available)
    updated = Budget(**{k: v + getattr(credit, k) for k, v in balance.model_dump().items()})
    db.execute("UPDATE pools SET available=? WHERE task=?", (updated.model_dump_json(), task))


def _stop(db, task, grant):
    if grant.phase == "reserved":
        phase = "released"
        _refund(db, task, grant.reserve, Budget(calls=0, tokens=0, reads=0))
    else:
        phase = "unknown"
    db.execute("UPDATE assignments SET phase=? WHERE attempt=?", (phase, grant.fence.attempt))
    return phase


def expire(db, task, now, event):
    """Make expiry observable, including when there is no replacement claim."""
    _, grants = balances(db, task)
    for grant in grants:
        if grant.phase != "unknown" and now >= grant.until:
            phase = _stop(db, task, grant)
            event(db, task, "expiry_" + grant.fence.attempt, phase, grant.fence.item)


def _claim(db, task, state, command, now):
    if not any(command.reserve.model_dump().values()):
        raise blocked("EMPTY_RESERVATION")
    if command.item is not None:
        item = command.item
        status = state.state(item)
        if status == "unknown":
            raise blocked("RECONCILE_REQUIRED")
        if status != "ready":
            raise blocked("CARD_NOT_READY")
    else:
        item = next((c.id for c in state.cards if state.state(c.id) == "ready"), None)
        if item is None:
            raise blocked("NO_READY_CARD")
    available = state.available.subtract(command.reserve)
    generation = db.execute(
        "SELECT coalesce(max(generation),0)+1 FROM assignments WHERE task=? AND item=?", (task, item)
    ).fetchone()[0]
    fence = Fence(item=item, worker=command.worker, generation=generation, attempt=uuid4().hex)
    grant = Grant(fence=fence, until=now + command.seconds, reserve=command.reserve)
    db.execute("UPDATE pools SET available=? WHERE task=?", (available.model_dump_json(), task))
    db.execute(
        """INSERT INTO assignments(task,item,generation,worker,attempt,until,phase,reserved)
                  VALUES(?,?,?,?,?,?,'reserved',?)""",
        (task, item, generation, command.worker, fence.attempt, grant.until, grant.reserve.model_dump_json()),
    )
    return grant


def transition(db, task: int, state: WorkState, command, now: int, event):
    if isinstance(command, (EnableWorkers, Claim)) and state.version != command.expected_version:
        raise blocked("STALE_PLAN")
    if isinstance(command, EnableWorkers):
        if state.available is not None:
            raise blocked("POOL_ALREADY_SET")
        if state.execution and command.execution != state.execution:
            raise blocked("EXECUTION_CONFLICT")
        limit = command.limit.model_dump_json()
        db.execute("INSERT INTO pools VALUES(?,?,?)", (task, limit, limit))
        db.execute("UPDATE tasks SET execution=? WHERE id=?", (command.execution, task))
        return event(db, task, command.command_id, "workers_enabled")
    if state.available is None:
        raise blocked("WORKERS_DISABLED")
    if isinstance(command, Claim):
        grant = _claim(db, task, state, command, now)
        return event(db, task, command.command_id, "reserved", grant.fence.item, grant)

    current = next((g for g in state.assignments if g.fence == command.fence), None)
    if current is None:
        raise blocked("STALE_WORKER")
    attempt = current.fence.attempt
    item = current.fence.item
    if isinstance(command, Reconcile):
        if current.phase != "unknown":
            raise blocked("NOT_UNCERTAIN")
    elif current.phase == "unknown" or now >= current.until:
        raise blocked("STALE_WORKER")
    elif isinstance(command, Renew):
        grant = Grant(fence=current.fence, until=current.until + command.seconds, reserve=current.reserve)
        db.execute("UPDATE assignments SET until=? WHERE attempt=?", (grant.until, attempt))
        return event(db, task, command.command_id, "renewed", item, grant)
    elif isinstance(command, Revoke):
        return event(db, task, command.command_id, _stop(db, task, current), item)
    elif isinstance(command, Dispatch):
        if current.phase != "reserved":
            raise blocked("ALREADY_DISPATCHED")
        db.execute("UPDATE assignments SET phase='sent' WHERE attempt=?", (attempt,))
        return event(db, task, command.command_id, "sent", item)
    elif not isinstance(command, (Complete, Settle)) or current.phase != "sent":
        raise blocked("NOT_DISPATCHED")

    _refund(db, task, current.reserve, command.used)
    evidence = command.evidence if isinstance(command, Reconcile) else None
    fact = None if isinstance(command, Settle) else command.fact
    phase = "settled" if isinstance(command, Settle) else "recorded" if fact else "reconciled"
    if fact:
        db.execute("INSERT INTO results VALUES(?,?,?)", (task, item, fact))
    db.execute(
        "UPDATE assignments SET phase=?,used=?,reconciliation=? WHERE attempt=?",
        (phase, command.used.model_dump_json(), evidence, attempt),
    )
    return event(db, task, command.command_id, phase, item)
