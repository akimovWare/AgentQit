"""Single-host checkpoints. Never hold a write lock across a read or review."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from pathlib import Path

from pydantic import ValidationError

from qa_autonomous.adapters.sqlite import SQLiteStore, publish, read_bundle
from qa_autonomous.feature.cycle_state import Cycle
from qa_autonomous.sdk.messages import Stamp, canonical, digest, rejected, utc_now


class SQLiteCycles:
    def __init__(self, path: Path, *, clock: Callable[[], Stamp] = utc_now):
        self._db = SQLiteStore(path)
        self.clock = clock

    @staticmethod
    def _latest(db: sqlite3.Connection, project: str, request_id: str) -> Cycle | None:
        row = db.execute(
            "SELECT position,state,checksum FROM cycle_log WHERE project=? AND request_id=? "
            "ORDER BY position DESC LIMIT 1",
            (project, request_id),
        ).fetchone()
        if not row:
            return None
        try:
            run = Cycle.model_validate_json(row[1])
        except ValidationError:
            raise rejected("CORRUPT_STATE") from None
        if (run.version, run.profile.project, run.request.request_id, digest(run)) != (
            row[0],
            project,
            request_id,
            row[2],
        ):
            raise rejected("CORRUPT_STATE")
        run.verify()
        return run

    @staticmethod
    def _append(db: sqlite3.Connection, run: Cycle) -> None:
        db.execute(
            "INSERT INTO cycle_log VALUES (?,?,?,?,?,?)",
            (run.profile.project, run.request.request_id, run.version, run.reason, canonical(run), digest(run)),
        )

    def _start(self, run: Cycle) -> Cycle:
        with self._db.transaction(create=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS cycle_log(
                project TEXT NOT NULL, request_id TEXT NOT NULL, position INTEGER NOT NULL,
                event TEXT NOT NULL, state BLOB NOT NULL, checksum TEXT NOT NULL,
                PRIMARY KEY(project,request_id,position))""")
            current = self._latest(db, run.profile.project, run.request.request_id)
            if current:
                if (
                    current.request != run.request
                    or digest(current.profile) != digest(run.profile)
                    or bool(current.session) != bool(run.session)
                    or (run.session and current.stamp != run.stamp)
                ):
                    raise rejected("REQUEST_CONFLICT", "Use a new request ID for changed inputs.")
                if current.stamp != run.stamp:
                    raise rejected("PREPARED_TASK_CHANGED")
                return current
            if run.version or run.terminal or run.actions or run.samples or run.flow.audit.facts:
                raise rejected("INVALID_INITIAL_STATE")
            self._append(db, run)
            return run

    def _save(self, previous: Cycle, updated: Cycle, until: Stamp | None) -> Cycle:
        with self._db.transaction() as db:
            current = self._latest(db, previous.profile.project, previous.request.request_id)
            if not current or current.terminal or digest(current) != digest(previous):
                raise rejected("STALE_WRITER")
            now = self.clock()
            if not previous.at <= updated.at <= now:
                raise rejected("CLOCK_MOVED")
            if until is not None and now >= until:
                raise rejected("STALE_RESPONSE")
            self._append(db, updated)
            if updated.terminal:
                publish(db, updated.run_id, updated.snapshot())
            return updated

    def _report(self, project: str, request_id: str) -> dict:
        with self._db.transaction() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='cycle_log'").fetchone():
                raise rejected("RUN_NOT_FOUND")
            run = self._latest(db, project, request_id)
            if not run:
                raise rejected("RUN_NOT_FOUND")
            return read_bundle(db, run.run_id, run.snapshot())

    async def lookup(self, project: str, request_id: str) -> Cycle | None:
        def read():
            if not self._db.path.exists():
                return None
            with self._db.transaction() as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='cycle_log'").fetchone():
                    return None
                return self._latest(db, project, request_id)

        try:
            return await asyncio.to_thread(read)
        except (OSError, sqlite3.Error):
            raise rejected("CYCLE_STORE_ERROR") from None

    async def start(self, run: Cycle) -> Cycle:
        return await asyncio.to_thread(self._start, run)

    async def save(self, previous: Cycle, *, until: Stamp | None = None, **changes) -> Cycle:
        if changes.keys() - {"at", "status", "reason", "flow", "actions", "samples", "session"}:
            raise rejected("PIN_MISMATCH")
        updated = previous.model_copy(update={**changes, "version": previous.version + 1})
        updated.verify()
        return await asyncio.to_thread(self._save, previous, updated, until)

    async def report(self, project: str, request_id: str) -> dict:
        return await asyncio.to_thread(self._report, project, request_id)
