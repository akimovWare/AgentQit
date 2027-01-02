"""Project-scoped read model for local clients. Never serialize private work records wholesale."""

import asyncio
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from qa_runtime.adapters.sqlite_work import SQLiteWork, _state
from qa_runtime.work import Budget, Grant, Hash, Id, Key, Record, blocked


class Item(Record):
    id: Id
    stage: Id
    state: Id
    requirements: tuple[Id, ...]
    depends_on: tuple[Id, ...]
    parent: Id | None
    origin: Hash | None
    fact: Hash | None
    worker: Id | None
    until: int | None


class Task(Record):
    request_id: Id
    source: Id
    revision: Id
    version: int
    planning: Id
    reason: Id | None
    execution: Id | None
    open_requirements: tuple[Id, ...]
    cards: tuple[Item, ...]
    available: Budget | None


class Snapshot(Record):
    schema_id: Literal["work.board/v1"] = "work.board/v1"
    project: Id
    cursor: str
    tasks: tuple[Task, ...]
    next_request: Id | None = None


class Event(Record):
    cursor: str
    at: str
    request_id: Id
    version: int
    kind: Id
    item: Id | None
    worker: Id | None


class Changes(Record):
    schema_id: Literal["work.events/v1"] = "work.events/v1"
    project: Id
    cursor: str
    events: tuple[Event, ...]
    more: bool
    reset: Snapshot | None = None


def _view(db, project, request):
    try:
        key = Key(project=project, request_id=request)
    except ValidationError:
        raise blocked("TASK_NOT_FOUND") from None
    state = _state(db, key)
    assignments = {a.fence.item: a for a in state.assignments}
    results = {r.card: r.fact for r in state.results}
    cards = []
    for c in state.cards:
        assigned = assignments.get(c.id)
        cards.append(
            Item(
                id=c.id,
                stage=c.stage,
                state=state.state(c.id),
                requirements=c.requirements,
                depends_on=c.depends_on,
                parent=c.parent,
                origin=c.origin,
                fact=results.get(c.id),
                worker=assigned.fence.worker if assigned else None,
                until=assigned.until if assigned else None,
            )
        )
    return Task(
        request_id=request,
        source=state.submission.source,
        revision=state.submission.revision,
        version=state.version,
        planning=state.status,
        reason=state.reason,
        execution=state.execution,
        open_requirements=state.open_requirements,
        cards=tuple(cards),
        available=state.available,
    )


def _head(db, project):
    row = db.execute(
        """SELECT anchor FROM events e JOIN tasks t ON t.id=e.task
                      WHERE t.project=? ORDER BY sequence DESC LIMIT 1""",
        (project,),
    ).fetchone()
    return row[0] if row else "start"


def _limit(limit):
    if type(limit) is not int or not 1 <= limit <= 200:
        raise blocked("INVALID_PAGE_SIZE")


def _snapshot(db, project, limit, after=None, at=None):
    cursor = _head(db, project)
    if after is not None and cursor != at:
        raise blocked("REFRESH_BOARD")
    rows = db.execute(
        """SELECT request_id FROM tasks WHERE project=? AND request_id>?
                       ORDER BY request_id LIMIT ?""",
        (project, after or "", limit + 1),
    ).fetchall()
    tasks = tuple(_view(db, project, row[0]) for row in rows[:limit])
    return Snapshot(
        project=project, cursor=cursor, tasks=tasks, next_request=tasks[-1].request_id if len(rows) > limit else None
    )


def _events(db, project, after, limit, request):
    if (
        request is not None
        and not db.execute("SELECT 1 FROM tasks WHERE project=? AND request_id=?", (project, request)).fetchone()
    ):
        raise blocked("TASK_NOT_FOUND")
    position = 0
    if after != "start":
        row = db.execute(
            """SELECT e.sequence FROM events e JOIN tasks t ON t.id=e.task
                          WHERE t.project=? AND e.anchor=?""",
            (project, after),
        ).fetchone()
        if row is None:
            reset = _snapshot(db, project, limit)
            return Changes(project=project, cursor=reset.cursor, events=(), more=False, reset=reset)
        position = row[0]
    rows = db.execute(
        """SELECT e.anchor,e.at,t.request_id,e.version,e.kind,e.item,e.grant_data
                       FROM events e JOIN tasks t ON t.id=e.task
                       WHERE t.project=? AND e.sequence>? AND (? IS NULL OR t.request_id=?)
                       ORDER BY e.sequence LIMIT ?""",
        (project, position, request, request, limit + 1),
    ).fetchall()
    events = tuple(
        Event(
            cursor=r[0],
            at=r[1],
            request_id=r[2],
            version=r[3],
            kind=r[4],
            item=r[5],
            worker=Grant.model_validate_json(r[6]).fence.worker if r[6] else None,
        )
        for r in rows[:limit]
    )
    more = len(rows) > limit
    return Changes(project=project, cursor=events[-1].cursor if more else _head(db, project), events=events, more=more)


class Board:
    """The host selects one private file and authorized project before serving client requests."""

    def __init__(self, path: Path, *, project: str):
        self._store = SQLiteWork(path)
        try:
            self._project = Key(project=project, request_id="scope").project
        except ValidationError:
            raise blocked("INVALID_BOARD_SCOPE") from None

    async def snapshot(self, *, limit: int = 50, after_request: str | None = None, at: str | None = None) -> Snapshot:
        _limit(limit)
        return await asyncio.to_thread(self._store._transaction, _snapshot, self._project, limit, after_request, at)

    async def task(self, request_id: str) -> Snapshot:
        def read(db):
            task = _view(db, self._project, request_id)
            return Snapshot(project=self._project, cursor=_head(db, self._project), tasks=(task,))

        return await asyncio.to_thread(self._store._transaction, read)

    async def events(self, *, after: str = "start", limit: int = 50, request_id: str | None = None) -> Changes:
        _limit(limit)
        return await asyncio.to_thread(self._store._transaction, _events, self._project, after, limit, request_id)

    async def aclose(self) -> None:
        await self._store.aclose()
