"""One private SQLite database per task journal, opened only inside a journal worker."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from qa_runtime import evidence
from qa_runtime.contracts import CommandResult, ExecutionOutcome, ExitCode, ResultStatus, RetryAdvice
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import SQLITE_NAME, EvidenceRecord, EvidenceScope, JournalCodec, RunManifest
from qa_runtime.security import Redactor

_BUSY_SECONDS = 0.25
_SCHEMA = (
    "CREATE TABLE journal (slot INTEGER PRIMARY KEY CHECK (slot=1), case_id TEXT NOT NULL UNIQUE, "
    "session_id TEXT NOT NULL, manifest BLOB NOT NULL)",
    "CREATE TABLE attempts (case_id TEXT NOT NULL REFERENCES journal(case_id), attempt_id TEXT NOT NULL, "
    "started_utc TEXT NOT NULL, finished INTEGER NOT NULL CHECK (finished IN (0,1)), summary BLOB, "
    "payload BLOB NOT NULL, PRIMARY KEY (case_id, attempt_id))",
    # Small summary pages can be answered directly from this covering index.
    "CREATE INDEX ordered_attempts ON attempts(case_id, started_utc, attempt_id, finished, summary)",
    "PRAGMA user_version = 1",
)
_PAGE = (
    "SELECT started_utc, attempt_id, finished, summary FROM attempts WHERE case_id=? "
    "ORDER BY started_utc, attempt_id LIMIT ? OFFSET ?"
)


class _Error(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str
    execution_outcome: ExecutionOutcome | None
    retry_advice: RetryAdvice | None


class _Result(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: ResultStatus
    exit_code: int
    run_id: str
    error: _Error | None


class _Summary(BaseModel):
    """Never forward arbitrary stored keys through the summary-only API."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["qa.evidence/v1"]
    attempt_id: str
    operation_id: str
    started_at: datetime
    input_keys: list[str]
    result: _Result | None
    omitted: Literal["result", "input_and_result"] | None = None


def _order(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("Missing time zone")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _summary(record: EvidenceRecord) -> bytes | None:
    summary = record.summary()
    # The file store decodes the canonical, sorted record before indexing it.
    summary["input_keys"].sort()
    encoded = evidence._encode(summary)
    return encoded if len(encoded) <= 16 * 1024 else None


def _busy() -> RuntimeFailure:
    return RuntimeFailure(
        ExitCode.ENVIRONMENT_UNAVAILABLE,
        "EVIDENCE_BUSY",
        "Evidence journal is busy. Wait for the current owner and inspect the attempt before retrying.",
        source="evidence",
        execution_outcome="not_sent",
    )


class SQLiteStore(JournalCodec):
    """Transaction and connection ownership never extend beyond one method call."""

    def __init__(self, directory: Path, *, redactor: Redactor | None = None) -> None:
        super().__init__(directory, redactor=redactor)
        self.path = self.directory / SQLITE_NAME
        parent = self.directory.parent.name
        self._session = parent if self.directory.name == "journal" and parent.startswith("session_") else ""
        self._case_id: str | None = None

    def _reserve(self, directory: int) -> bool:
        # Serialize only first creation. File-store initializers take a shared
        # lock, so concurrent selection cannot mix two formats in a directory.
        deadline = time.monotonic() + _BUSY_SECONDS
        while True:
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise _busy() from None
                time.sleep(0.005)
        names = os.listdir(directory)
        if "manifest.json" in names or any(n.startswith("attempt_") and n.endswith(".json") for n in names):
            raise self._invalid_failure()
        if SQLITE_NAME in names:
            return False
        if self._case_id is not None or any(n.startswith(SQLITE_NAME + "-") for n in names):
            raise self._invalid_failure()
        os.fchmod(directory, 0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        descriptor = os.open(SQLITE_NAME, flags, 0o600, dir_fd=directory)
        try:
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        return True

    def _private(self, directory: int) -> os.stat_result:
        # Do not open/close the database to inspect it. POSIX releases other
        # connections' process-scoped locks on close of an unrelated descriptor.
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise self._invalid_failure()
        if not os.path.samestat(info, self.directory.lstat()):
            raise self._invalid_failure()
        try:
            os.stat("manifest.json", dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise self._invalid_failure()
        for suffix in ("-wal", "-shm", "-journal", ""):
            try:
                info = os.stat(SQLITE_NAME + suffix, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                if suffix:
                    continue
                raise self._invalid_failure() from None
            if (
                suffix in {"-wal", "-shm"}
                or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                # A concurrent COMMIT can unlink its rollback journal during stat().
                or (info.st_nlink != 1 and not (suffix == "-journal" and info.st_nlink == 0))
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise self._invalid_failure()
        return info

    def _initialize(self, db: sqlite3.Connection, scope: EvidenceScope) -> None:
        manifest = RunManifest(scope=scope)
        encoded = self._encode_new(manifest.model_dump(mode="json", warnings="error"))
        for statement in _SCHEMA:
            db.execute(statement)
        db.execute("INSERT INTO journal VALUES (1,?,?,?)", (manifest.case_id, self._session, encoded))

    def _read_manifest(self, db: sqlite3.Connection) -> RunManifest:
        if db.execute("PRAGMA user_version").fetchone() != (1,):
            raise self._invalid_failure()
        row = db.execute("SELECT case_id, session_id, manifest FROM journal WHERE slot=1").fetchone()
        if row is None or row[1] != self._session or self._case_id not in (None, row[0]):
            raise self._invalid_failure()
        manifest = self._decode_manifest(self._decode(row[2]))
        if row[0] != manifest.case_id:
            raise self._invalid_failure()
        return manifest

    def _decode(self, blob: bytes) -> dict[str, Any]:
        if not isinstance(blob, bytes):
            raise self._invalid_failure()
        if len(blob) > evidence.MAX_EVIDENCE_BYTES:
            raise self._too_large_failure()
        data = json.loads(blob)
        if not isinstance(data, dict):
            raise self._invalid_failure()
        return data

    @contextmanager
    def _transaction(
        self, *, write: bool = False, initialize: EvidenceScope | None = None
    ) -> Iterator[tuple[sqlite3.Connection, RunManifest]]:
        try:
            if initialize is not None:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            with self._directory_descriptor() as directory:
                create = initialize is not None and self._reserve(directory)
                identity = self._private(directory)
                # mode=rw prevents an unexpected recreation after deletion. SQLite
                # owns all subsequent descriptors, including hot journal recovery.
                uri = self.path.as_uri() + "?mode=rw"
                with closing(sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS, autocommit=True)) as db:
                    if not os.path.samestat(identity, self._private(directory)):
                        raise self._invalid_failure()
                    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, evidence.MAX_EVIDENCE_BYTES + 64 * 1024)
                    db.execute("PRAGMA trusted_schema=OFF")
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA secure_delete=ON")
                    db.execute("PRAGMA temp_store=MEMORY")
                    db.execute("PRAGMA synchronous=EXTRA")
                    if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                        raise self._invalid_failure()
                    # Explicit SQL transaction. close() rolls back an uncommitted
                    # transaction on every exception, including cancellation.
                    db.execute("BEGIN IMMEDIATE" if write or create else "BEGIN")
                    if create:
                        self._initialize(db, initialize)
                    manifest = self._read_manifest(db)
                    if initialize is not None:
                        self._check_scope(manifest, initialize)
                    yield db, manifest
                    db.execute("COMMIT")
                if create:
                    os.fsync(directory)
        except sqlite3.IntegrityError:
            raise self._conflict_failure() from None
        except sqlite3.Error as error:
            code = getattr(error, "sqlite_errorcode", 0) & 255
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise _busy() from None
            if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_ERROR, sqlite3.SQLITE_TOOBIG):
                raise self._invalid_failure() from None
            raise self._io_failure() from None
        except OSError:
            raise self._io_failure() from None
        except (ValueError, TypeError, OverflowError):
            raise self._invalid_failure() from None

    def initialize(self, scope: EvidenceScope) -> RunManifest:
        with self._transaction(initialize=scope) as (_, manifest):
            pass
        self._scope = scope.model_copy(deep=True)
        self._case_id = manifest.case_id
        return manifest

    def manifest(self) -> RunManifest:
        with self._transaction() as (_, manifest):
            self._case_id = manifest.case_id
            self._scope = manifest.scope.model_copy(deep=True)
        return manifest

    def begin(
        self,
        operation_id: str,
        params: dict[str, Any],
        *,
        requested_input: dict[str, Any] | None = None,
        started_at: datetime | None = None,
    ) -> EvidenceRecord:
        with self._transaction(write=True) as (db, manifest):
            record = self._pending(operation_id, params, requested_input, started_at)
            encoded = self._encode_new(record.payload())
            db.execute(
                "INSERT INTO attempts VALUES (?,?,?,0,?,?)",
                (manifest.case_id, record.attempt_id, _order(record.started_at), _summary(record), encoded),
            )
        return record

    def _get(self, db: sqlite3.Connection, case_id: str, attempt_id: str) -> EvidenceRecord:
        row = db.execute(
            "SELECT started_utc, finished, payload FROM attempts WHERE case_id=? AND attempt_id=?",
            (case_id, self._attempt_id(attempt_id)),
        ).fetchone()
        if row is None:
            raise self._invalid_failure()
        record = self._record(self._decode(row[2]), attempt_id)
        if row[0] != _order(record.started_at) or row[1] != (record.result is not None):
            raise self._invalid_failure()
        return record

    def get(self, attempt_id: str) -> EvidenceRecord:
        with self._transaction() as (db, manifest):
            return self._get(db, manifest.case_id, attempt_id)

    def finish(self, record: EvidenceRecord, result: CommandResult) -> Path:
        with self._transaction(write=True) as (db, manifest):
            existing = self._get(db, manifest.case_id, record.attempt_id)
            completed, encoded = self._completion(existing, record, result)
            changed = db.execute(
                "UPDATE attempts SET finished=1, summary=?, payload=? WHERE case_id=? AND attempt_id=? AND finished=0",
                (_summary(completed), encoded, manifest.case_id, record.attempt_id),
            ).rowcount
            if changed != 1:
                raise self._conflict_failure()
        if completed.omitted:
            result.warnings.append(evidence._OMISSION_WARNING)
        return self.path

    def reference(self, attempt_id: str) -> str:
        return self._attempt_id(attempt_id)

    def page(self, *, limit: int = 20, offset: int = 0, detail: bool = False) -> dict[str, Any]:
        self._check_page(limit, offset)
        with self._transaction() as (db, manifest):
            case_id = manifest.case_id
            total = db.execute("SELECT count(*) FROM attempts WHERE case_id=?", (case_id,)).fetchone()[0]
            attempts = []
            for started, attempt_id, finished, summary in db.execute(_PAGE, (case_id, limit, min(offset, total))):
                if detail or summary is None:
                    item = self._get(db, case_id, attempt_id)
                    attempts.append(item.detail() if detail else item.summary())
                else:
                    data = self._decode(summary)
                    value = _Summary.model_validate(data)
                    if (
                        value.attempt_id != self._attempt_id(attempt_id)
                        or started != _order(value.started_at)
                        or finished != (value.result is not None)
                    ):
                        raise self._invalid_failure()
                    attempts.append(data)
            return {"attempts": attempts, "total": total, "offset": offset, "limit": limit}

    def records(self, *, oversized_attempts: list[str] | None = None) -> tuple[EvidenceRecord, ...]:
        with self._transaction() as (db, manifest):
            records = []
            for (attempt_id,) in db.execute(
                "SELECT attempt_id FROM attempts WHERE case_id=? ORDER BY started_utc, attempt_id",
                (manifest.case_id,),
            ):
                try:
                    records.append(self._get(db, manifest.case_id, attempt_id))
                except RuntimeFailure as error:
                    if error.code != "EVIDENCE_TOO_LARGE" or oversized_attempts is None:
                        raise
                    oversized_attempts.append(attempt_id)
            if oversized_attempts:
                oversized_attempts.sort()
            return tuple(records)
