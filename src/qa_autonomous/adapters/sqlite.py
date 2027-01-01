"""Single-host store with short compare-and-swap transactions and immutable report publication."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from qa_autonomous.core.state import TERMINAL, Run
from qa_autonomous.reports.render import bundle, manifest
from qa_autonomous.sdk.messages import canonical, digest, rejected

DDL = """
CREATE TABLE IF NOT EXISTS runs(
 id TEXT PRIMARY KEY, project TEXT NOT NULL, owner TEXT NOT NULL, request_id TEXT NOT NULL, hash TEXT NOT NULL,
 version INTEGER NOT NULL, state BLOB NOT NULL, checksum TEXT NOT NULL, UNIQUE(project,request_id)
);
CREATE TABLE IF NOT EXISTS journal(
 run_id TEXT NOT NULL, version INTEGER NOT NULL, kind TEXT NOT NULL, at TEXT NOT NULL, checksum TEXT NOT NULL,
 PRIMARY KEY(run_id,version)
);
CREATE TABLE IF NOT EXISTS reports(
 run_id TEXT PRIMARY KEY, manifest BLOB NOT NULL, document BLOB NOT NULL, markdown BLOB NOT NULL
);
"""


class SQLiteStore:
    def __init__(self, path: Path):
        self.path = path.expanduser()

    @contextmanager
    def transaction(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        if self.path.is_symlink() or not self.path.is_file():
            raise rejected("RUN_NOT_FOUND")
        info = self.path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise rejected("PRIVATE_STORE_REQUIRED")
        con = sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", timeout=10, uri=True, isolation_level=None)
        try:
            if create:
                con.executescript(DDL)
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.commit()
        finally:
            con.close()

    @staticmethod
    def _decode(row: tuple | None, owner: str) -> Run:
        if not row or row[0] != owner:
            raise rejected("RUN_NOT_FOUND")
        run = Run.model_validate_json(row[1])
        if run.owner != owner or digest(run) != row[2]:
            raise rejected("CORRUPT_STATE")
        return run

    def _create(self, run: Run) -> Run:
        with self.transaction(create=True) as db:
            row = db.execute(
                "SELECT owner,state,checksum FROM runs WHERE project=? AND request_id=?",
                (run.plan.project, run.request_id),
            ).fetchone()
            if row:
                old = self._decode(row, run.owner)
                if old.request_hash != run.request_hash:
                    raise rejected("REQUEST_CONFLICT")
                return old
            if run.previous_run:
                old = self._read(db, run.previous_run, run.owner)
                if old.plan.project != run.plan.project or old.status not in TERMINAL:
                    raise rejected("INVALID_PREVIOUS_RUN")
            db.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?)",
                (
                    run.run_id,
                    run.plan.project,
                    run.owner,
                    run.request_id,
                    run.request_hash,
                    0,
                    canonical(run),
                    digest(run),
                ),
            )
            db.execute(
                "INSERT INTO journal VALUES (?,?,?,?,?)", (run.run_id, 0, "accepted", run.created_at, digest(run))
            )
            return run

    def _read(self, db: sqlite3.Connection, run_id: str, owner: str) -> Run:
        row = db.execute("SELECT owner,state,checksum FROM runs WHERE id=?", (run_id,)).fetchone()
        run = self._decode(row, owner)
        if run.run_id != run_id:
            raise rejected("CORRUPT_STATE")
        return run

    def _load(self, run_id: str, owner: str) -> Run:
        with self.transaction() as db:
            return self._read(db, run_id, owner)

    def _save(self, run: Run, event: str, now: str) -> Run:
        with self.transaction() as db:
            previous = self._read(db, run.run_id, run.owner)
            if previous.version != run.version or previous.status in TERMINAL:
                raise rejected("STALE_WRITER")
            if previous.plan.ref != run.plan.ref or previous.request_hash != run.request_hash:
                raise rejected("PIN_MISMATCH")
            updated = run.model_copy(update={"version": run.version + 1})
            if updated.status in TERMINAL:
                if previous.status != "FINALIZING" or not updated.snapshot or previous.snapshot != updated.snapshot:
                    raise rejected("INVALID_FINALIZATION")
                publish(db, run.run_id, updated.snapshot)
            db.execute(
                "UPDATE runs SET version=?,state=?,checksum=? WHERE id=? AND version=?",
                (updated.version, canonical(updated), digest(updated), run.run_id, run.version),
            )
            db.execute(
                "INSERT INTO journal VALUES (?,?,?,?,?)", (run.run_id, updated.version, event, now, digest(updated))
            )
            return updated

    def _report(self, run_id: str, owner: str) -> dict:
        with self.transaction() as db:
            run = self._read(db, run_id, owner)
            if run.status not in TERMINAL:
                raise rejected("REPORT_PENDING")
            return read_bundle(db, run_id, run.snapshot)

    async def create(self, run: Run) -> Run:
        return await asyncio.to_thread(self._create, run)

    async def load(self, run_id: str, owner: str) -> Run:
        return await asyncio.to_thread(self._load, run_id, owner)

    async def save(self, run: Run, event: str, now: str) -> Run:
        return await asyncio.to_thread(self._save, run, event, now)

    async def report(self, run_id: str, owner: str) -> dict:
        return await asyncio.to_thread(self._report, run_id, owner)

    async def aclose(self) -> None:
        """All handles close at the end of their transaction."""


def publish(db: sqlite3.Connection, run_id: str, snapshot: dict) -> None:
    objects = bundle(snapshot)
    index = manifest(snapshot, objects)
    db.execute(
        "INSERT INTO reports VALUES (?,?,?,?)",
        (run_id, canonical(index), objects["application/json"], objects["text/markdown"]),
    )


def read_bundle(db: sqlite3.Connection, run_id: str, snapshot: dict) -> dict:
    row = db.execute("SELECT manifest,document,markdown FROM reports WHERE run_id=?", (run_id,)).fetchone()
    if not row:
        raise rejected("REPORT_UNAVAILABLE")
    index = manifest(snapshot, {"application/json": row[1], "text/markdown": row[2]})
    if canonical(index) != row[0]:
        raise rejected("REPORT_UNVERIFIED")
    return {"manifest": index, "report": json.loads(row[1]), "markdown": row[2].decode()}
