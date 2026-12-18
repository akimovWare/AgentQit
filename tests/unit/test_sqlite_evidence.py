"""SQLite-specific process, interruption, permission and isolation guarantees."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from threading import Event

import pytest

from qa_runtime.adapters.sqlite_evidence import _PAGE, SQLiteStore
from qa_runtime.contracts import CommandResult
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import SQLITE_NAME, EvidenceScope, RunStore

SCOPE = EvidenceScope(product="sample", profile="qa", profile_digest="one", registry_digest="two")


def success(value):
    return CommandResult.success(
        command="invoke example.read",
        run_id="run_test",
        environment="qa",
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
        duration_ms=1,
        result={"value": value},
    )


@pytest.fixture
def store(tmp_path):
    db = SQLiteStore(tmp_path / "journal")
    db.initialize(SCOPE)
    return db


def test_crash_after_update_before_commit_recovers_private_pending_record(store):
    pending = store.begin("example.read", {"number": 1})
    # Force page spill and exit with an open transaction and rollback journal.
    code = """
import os
import sqlite3
import sys
from pathlib import Path
from qa_runtime.adapters.sqlite_evidence import SQLiteStore
from qa_runtime.contracts import CommandResult

original = sqlite3.connect
def connection(*args, **kwargs):
    db = original(*args, **kwargs)
    db.execute("PRAGMA cache_size=2")
    db.set_trace_callback(lambda sql: os._exit(23) if sql == "COMMIT" else None)
    return db

store = SQLiteStore(Path(sys.argv[1]))
pending = store.get(sys.argv[2])
result = CommandResult.model_validate_json(sys.argv[3])
result.result = {"body":"x"*2_000_000}
os.umask(0)
sqlite3.connect = connection
store.finish(pending, result)
"""
    process = subprocess.run(
        [sys.executable, "-c", code, str(store.directory), pending.attempt_id, success(0).model_dump_json()],
        timeout=60,
    )
    assert process.returncode == 23
    assert stat.S_IMODE(store.directory.stat().st_mode) == 0o700
    sidecar = store.directory / f"{SQLITE_NAME}-journal"
    assert sidecar.stat().st_size > 0
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (sidecar, store.path))
    recovered = SQLiteStore(store.directory)
    recovered.initialize(SCOPE)
    assert recovered.get(pending.attempt_id) == pending
    assert recovered.page()["attempts"] == [pending.summary()]
    recovered.finish(pending, success(2))
    assert store.get(pending.attempt_id).result.result == {"value": 2}
    assert list(store.directory.iterdir()) == [store.path]


def test_process_finishers_cannot_overwrite_a_committed_result(store):
    attempt = store.begin("example.read", {})
    code = """
import sys
from pathlib import Path
from qa_runtime.adapters.sqlite_evidence import SQLiteStore
from qa_runtime.errors import RuntimeFailure
from qa_runtime.contracts import CommandResult
from qa_runtime.evidence import EvidenceRecord

try:
    SQLiteStore(Path(sys.argv[1])).finish(EvidenceRecord.model_validate_json(sys.argv[2]),CommandResult.model_validate_json(sys.argv[3]))
except RuntimeFailure as error:
    assert error.code == "EVIDENCE_ATTEMPT_CONFLICT"
    sys.exit(23)
"""
    children = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(store.directory), attempt.model_dump_json(), success(n).model_dump_json()]
        )
        for n in range(2)
    ]
    exits = [child.wait(timeout=60) for child in children]
    assert sorted(exits) == [0, 23]
    assert store.get(attempt.attempt_id).result.result == {"value": exits.index(0)}
    assert store.page()["total"] == 1


def test_writer_survives_a_short_lock_then_records_exactly_one_attempt(store, monkeypatch):
    # An independent writer can be delayed by a burst of durable commits.
    # Wait for the competing connection to actually try to acquire the lock.
    entered = Event()
    connect = sqlite3.connect

    def observed_connect(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: entered.set() if sql == "BEGIN IMMEDIATE" else None)
        return db

    with ThreadPoolExecutor(max_workers=1) as pool, closing(connect(store.path, autocommit=True)) as owner:
        owner.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(sqlite3, "connect", observed_connect)
        attempt = pool.submit(store.begin, "example.read", {"index": 1})
        assert entered.wait(5)
        with pytest.raises(TimeoutError):
            attempt.result(timeout=0.35)
        owner.execute("COMMIT")
        pending = attempt.result(timeout=5)
    assert store.records() == (pending,)
    store.finish(pending, success(1))
    assert store.page()["total"] == 1


def test_contention_has_a_deadline_and_failed_commit_rolls_back(store):
    pending = store.begin("example.read", {})
    with closing(sqlite3.connect(store.path, autocommit=True)) as owner:
        owner.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        with pytest.raises(RuntimeFailure) as blocked:
            store.begin("example.read", {})
        assert time.monotonic() - started < 5
        assert blocked.value.code == "EVIDENCE_BUSY" and blocked.value.execution_outcome == "not_sent"
        assert store.get(pending.attempt_id) == pending
        owner.execute("ROLLBACK")
        # A reader can let BEGIN IMMEDIATE through but block the writer's COMMIT.
        owner.execute("BEGIN")
        assert owner.execute("SELECT count(*) FROM attempts").fetchone() == (1,)
        with pytest.raises(RuntimeFailure) as blocked:
            store.finish(pending, success(0))
        assert blocked.value.code == "EVIDENCE_BUSY"
        owner.execute("ROLLBACK")
    assert store.records() == (pending,)
    store.finish(pending, success(1))
    assert store.page()["total"] == 1


@pytest.mark.parametrize("suffix", ["", "-journal", "-wal", "-shm"])
@pytest.mark.parametrize("kind", ["link", "hardlink", "public"])
def test_database_and_sidecars_must_be_private_regular_files(store, tmp_path, suffix, kind):
    path = store.directory / (SQLITE_NAME + suffix)
    target = tmp_path / "outside"
    target.write_bytes(b"private-canary")
    target.chmod(0o600)
    if kind == "public":
        path.touch(exist_ok=True)
        path.chmod(0o644)
    else:
        path.unlink(missing_ok=True)
        if kind == "link":
            path.symlink_to(target)
        else:
            path.hardlink_to(target)
    for read in [store.page, store.manifest, lambda: store.begin("example.read", {})]:
        with pytest.raises(RuntimeFailure) as error:
            read()
        assert error.value.code == "EVIDENCE_INVALID" and "private-canary" not in str(error.value)
    assert target.read_bytes() == b"private-canary" and stat.S_IMODE(target.stat().st_mode) == 0o600


def test_no_implicit_creation_migration_or_downgrade(tmp_path, store):
    linked = tmp_path / "link"
    linked.symlink_to(store.directory, target_is_directory=True)
    with pytest.raises(RuntimeFailure):
        SQLiteStore(linked).initialize(SCOPE)
    legacy = RunStore(tmp_path / "legacy")
    legacy.initialize(SCOPE)
    legacy.begin("example.read", {})
    with pytest.raises(RuntimeFailure):
        SQLiteStore(legacy.directory).initialize(SCOPE)
    assert len(legacy.records()) == 1 and not (legacy.directory / SQLITE_NAME).exists()
    with pytest.raises(RuntimeFailure):
        RunStore(store.directory).initialize(SCOPE)
    assert not (store.directory / "manifest.json").exists()
    with closing(sqlite3.connect(store.path, autocommit=True)) as db:
        db.execute("PRAGMA user_version=2")
    with pytest.raises(RuntimeFailure):
        SQLiteStore(store.directory).initialize(SCOPE)
    store.path.unlink()
    with pytest.raises(RuntimeFailure):
        store.page()
    assert not store.path.exists()


def test_pinned_case_session_and_manifest_prevent_cross_scope_reads(tmp_path):
    first, second = [SQLiteStore(tmp_path / f"session_{n:032x}" / "journal") for n in (1, 2)]
    first.initialize(SCOPE)
    second.initialize(SCOPE)
    attempt = first.begin("example.read", {"private": "canary"})
    original = second.path.read_bytes()
    shutil.copyfile(first.path, second.path)
    for target in (second, SQLiteStore(second.directory)):
        for read in (target.page, target.manifest, partial(target.get, attempt.attempt_id)):
            with pytest.raises(RuntimeFailure):
                read()
    second.path.write_bytes(original)
    assert second.page()["total"] == 0
    manifest = first.manifest()
    manifest.scope.profile = "changed"
    with closing(sqlite3.connect(first.path, autocommit=True)) as db:
        db.execute("UPDATE journal SET manifest=?", (manifest.model_dump_json().encode(),))
    for read in (first.page, lambda: first.get(attempt.attempt_id), lambda: first.begin("example.read", {})):
        with pytest.raises(RuntimeFailure) as caught:
            read()
        assert caught.value.code == "EVIDENCE_SCOPE_MISMATCH"


def test_index_orders_by_instant_and_selective_detail_avoids_unrelated_payloads(store, monkeypatch):
    origin = datetime(2026, 1, 1, tzinfo=UTC)
    west = timezone(timedelta(hours=-5))
    rows = [
        store.begin("example.read", {"z": 2, "a": 1}, started_at=stamp)
        for stamp in (origin, (origin + timedelta(microseconds=1)).astimezone(west), origin.astimezone(west))
    ]
    for record in rows:
        store.finish(record, success("x" * 200_000))
    ids = [item.attempt_id for item in sorted(rows, key=lambda row: (row.started_at, row.attempt_id))]
    with closing(sqlite3.connect(store.path)) as db:
        explain = db.execute("EXPLAIN QUERY PLAN " + _PAGE, (store.manifest().case_id, 1, 0)).fetchall()
    assert any("COVERING INDEX ordered_attempts" in row[3] for row in explain)
    fetched = []
    get = store._get

    def fetch(db, case, item):
        fetched.append(item)
        return get(db, case, item)

    monkeypatch.setattr(store, "_get", fetch)
    summaries = store.page()["attempts"]
    assert [item["attempt_id"] for item in summaries] == ids and fetched == []
    assert all(item["input_keys"] == ["a", "z"] for item in summaries)
    [detail] = store.page(detail=True, offset=1, limit=1)["attempts"]
    assert fetched == [ids[1]] and detail["record_not_inlined"]
    assert "xxx" not in json.dumps(detail)
    assert store.reference(ids[0]) == ids[0]
    assert store.page(offset=2**100)["attempts"] == []


@pytest.mark.parametrize("field", ["summary", "payload", "started_utc", "finished"])
def test_malformed_journal_content_fails_closed(store, field):
    pending = store.begin("example.read", {})
    value = 1 if field == "finished" else b'{"private":"canary"}'
    with closing(sqlite3.connect(store.path, autocommit=True)) as db:
        db.execute(f"UPDATE attempts SET {field}=?", (value,))
    with pytest.raises(RuntimeFailure) as caught:
        store.page(detail=field == "payload")
    assert caught.value.code == "EVIDENCE_INVALID" and "canary" not in str(caught.value)
    with pytest.raises(RuntimeFailure):
        store.get("../" + pending.attempt_id)


@pytest.mark.parametrize("suffix", ["-journal", ""])
def test_concurrent_unlink_is_allowed_only_for_temporary_rollback_journal(store, tmp_path, monkeypatch, suffix):
    stale = tmp_path / "removed"
    with stale.open("wb") as stream:
        stale.chmod(0o600)
        stale.unlink()
        info = os.fstat(stream.fileno())
    assert info.st_nlink == 0
    original = os.stat

    def modified(name, *args, **kwargs):
        return info if name == SQLITE_NAME + suffix else original(name, *args, **kwargs)

    monkeypatch.setattr(os, "stat", modified)
    if suffix == "-journal":
        assert store.page()["total"] == 0
    else:
        with pytest.raises(RuntimeFailure):
            store.page()
