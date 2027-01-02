"""Read-only trial import from a stopped, compatible, single-owner backup."""

import asyncio
import os
import sqlite3
from contextlib import closing
from itertools import groupby
from pathlib import Path
from typing import Literal

from qa_autonomous.adapters.sqlite import read_bundle
from qa_autonomous.core.state import TERMINAL, Run
from qa_autonomous.feature.cycle_state import Cycle
from qa_autonomous.sdk.design import Fingerprint
from qa_autonomous.sdk.messages import Id, Message, Verdict, digest, rejected


class HistoricalReport(Message):
    store: Literal["runs", "cycle_log"]
    instance: Id
    owner: Id
    project: Id
    request_id: Id
    run_id: Id
    state_hash: Fingerprint
    snapshot_hash: Fingerprint
    manifest_hash: Fingerprint
    verdict: Verdict


def _runs(db, owner):
    for row in db.execute("SELECT id,project,owner,request_id,hash,version,state,checksum FROM runs ORDER BY id"):
        run = Run.model_validate_json(row[6])
        identity = (run.run_id, run.plan.project, run.owner, run.request_id, run.request_hash, run.version)
        if row[:6] != identity or digest(run) != row[7] or run.owner != owner:
            raise rejected("CORRUPT_STATE")
        journal = db.execute("SELECT version,checksum FROM journal WHERE run_id=? ORDER BY version", (run.run_id,))
        last = None
        for i, (version, checksum) in enumerate(journal):
            if i != version:
                raise rejected("CORRUPT_STATE")
            last = (i, checksum)
        if last != (run.version, row[7]):
            raise rejected("CORRUPT_STATE")
        if run.status not in TERMINAL or not run.snapshot:
            raise rejected("REPORT_PENDING")
        snapshot = run.snapshot
        if (snapshot["project"], snapshot["plan_ref"], snapshot["status"]) != (
            run.plan.project,
            run.plan.ref,
            run.status,
        ):
            raise rejected("CORRUPT_STATE")
        yield "runs", run.plan.project, run.request_id, run.run_id, row[7], snapshot


def _cycles(db):
    rows = db.execute("""SELECT project,request_id,position,event,state,checksum FROM cycle_log
                       ORDER BY project,request_id,position""")
    for key, group in groupby(rows, lambda row: row[:2]):
        previous = None
        for position, (_, _, index, event, blob, checksum) in enumerate(group):
            cycle = Cycle.model_validate_json(blob)
            if (cycle.profile.project, cycle.request.request_id) != key or cycle.request.project != key[0]:
                raise rejected("CORRUPT_STATE")
            if (position, index, event, checksum) != (cycle.version, cycle.version, cycle.reason, digest(cycle)):
                raise rejected("CORRUPT_STATE")
            if previous and (
                previous.terminal
                or previous.run_id != cycle.run_id
                or previous.request != cycle.request
                or previous.stamp != cycle.stamp
                or digest(previous.profile) != digest(cycle.profile)
            ):
                raise rejected("CORRUPT_STATE")
            cycle.verify()
            previous = cycle
        yield "cycle_log", *key, cycle.run_id, checksum, cycle.snapshot()


def _inspect(path, instance, owner, expected):
    try:
        path = path.expanduser()
        if path.is_symlink() or not path.is_file():
            raise rejected("RUN_NOT_FOUND")
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise rejected("PRIVATE_STORE_REQUIRED")
        if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            raise rejected("BACKUP_NOT_CLOSED")
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            if not {"runs", "journal", "reports"} <= tables:
                raise rejected("INCOMPATIBLE_BACKUP")
            entries = {}
            sources = [_runs(db, owner)]
            if "cycle_log" in tables:
                sources.append(_cycles(db))
            for source in sources:
                for store, project, request, run_id, checksum, snapshot in source:
                    if snapshot["run_id"] != run_id or run_id in entries:
                        raise rejected("CORRUPT_STATE")
                    index = read_bundle(db, run_id, snapshot)["manifest"]
                    entries[run_id] = HistoricalReport(
                        store=store,
                        instance=instance,
                        owner=owner,
                        project=project,
                        request_id=request,
                        run_id=run_id,
                        state_hash=checksum,
                        snapshot_hash=index["snapshot"],
                        manifest_hash=digest(index),
                        verdict=snapshot["verdict"],
                    )
            if entries.keys() != {r[0] for r in db.execute("SELECT run_id FROM reports")}:
                raise rejected("REPORT_UNVERIFIED")
            result = tuple(entries[k] for k in sorted(entries))
            if expected is not None and expected != result:
                raise rejected("INVENTORY_CHANGED")
            return result
    except (sqlite3.Error, OSError, TypeError, KeyError, ValueError, IndexError):
        raise rejected("INCOMPATIBLE_BACKUP") from None


async def trial_import(
    path: Path, *, instance: str, owner: str, expected: tuple[HistoricalReport, ...] | None = None
) -> tuple[HistoricalReport, ...]:
    """Build an in-memory reference catalog only. No synthetic events, data transfer or execution."""
    return await asyncio.to_thread(_inspect, path, instance, owner, expected)
