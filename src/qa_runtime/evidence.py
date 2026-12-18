from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import Lock
from typing import Any, Literal, Protocol

import anyio
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from qa_runtime.contracts import CommandResult, ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.lifecycle import drain
from qa_runtime.security import Redactor, SecretRedactor, redact_command_result

MAX_EVIDENCE_BYTES = 20_000_000
SQLITE_NAME = "evidence.sqlite3"
_OMISSION_WARNING = "Evidence exceeded the journal byte limit. Detail was omitted. Do not repeat the operation."


class EvidenceScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product: str
    profile: str
    profile_digest: str
    registry_digest: str


class RunManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["qa.run/v1"] = "qa.run/v1"
    case_id: str = Field(default_factory=lambda: f"case_{uuid.uuid4().hex}")
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    scope: EvidenceScope


class EvidenceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["qa.evidence/v1"] = "qa.evidence/v1"
    attempt_id: str = Field(default_factory=lambda: f"attempt_{uuid.uuid4().hex}")
    operation_id: str
    input: dict[str, Any] = Field(default_factory=dict)
    requested_input: dict[str, Any] | None = None
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    result: CommandResult | None = None
    omitted: Literal["result", "input_and_result"] | None = None

    def payload(self) -> dict[str, Any]:
        # Missing requested_input identifies legacy records. An empty request is meaningful.
        absent = {key for key in ("requested_input", "omitted") if getattr(self, key) is None}
        return self.model_dump(mode="json", warnings="error", exclude=absent)

    def summary(self) -> dict[str, Any]:
        payload = self.model_dump(mode="json", exclude={"input", "requested_input", "result"}, exclude_none=True)
        payload["input_keys"] = list(self.input)
        payload["result"] = None
        if self.result is not None:
            error = self.result.error
            payload["result"] = {
                "status": self.result.status,
                "exit_code": self.result.exit_code,
                "run_id": self.result.run_id,
                "error": None
                if error is None
                else {
                    "code": error.code,
                    "execution_outcome": error.execution_outcome,
                    "retry_advice": error.retry_advice,
                },
            }
        return payload

    def detail(self) -> dict[str, Any]:
        if len(self.model_dump_json()) <= 128 * 1024:
            return self.payload()
        payload = self.model_dump(mode="json", exclude={"input", "requested_input", "result"}, exclude_none=True)
        return {**payload, "result": None, "record_not_inlined": True}


class PendingDurabilityFailure(RuntimeFailure):
    """The pending name is visible but a directory sync failed. Never dispatch."""

    def __init__(self) -> None:
        super().__init__(
            ExitCode.ENVIRONMENT_UNAVAILABLE,
            "EVIDENCE_UNAVAILABLE",
            "Pending evidence was published but its durability could not be confirmed",
            source="evidence",
            execution_outcome="not_sent",
        )


class EvidenceStore(Protocol):
    """Synchronous store boundary. Async applications offload its blocking operations."""

    def initialize(self, scope: EvidenceScope) -> RunManifest: ...
    def manifest(self) -> RunManifest: ...
    def records(self, *, oversized_attempts: list[str] | None = None) -> tuple[EvidenceRecord, ...]: ...
    def begin(
        self,
        operation_id: str,
        params: dict[str, Any],
        *,
        requested_input: dict[str, Any] | None = None,
        started_at: datetime | None = None,
    ) -> EvidenceRecord: ...
    def finish(self, record: EvidenceRecord, result: CommandResult) -> Path: ...
    def get(self, attempt_id: str) -> EvidenceRecord: ...
    def page(self, *, limit: int = 20, offset: int = 0, detail: bool = False) -> dict[str, Any]: ...
    def reference(self, attempt_id: str) -> str: ...


async def journal_io[T](function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Drain a write before releasing its owner, even under direct asyncio cancellation."""
    return await drain(anyio.to_thread.run_sync(partial(function, *args, **kwargs)))


@dataclass(frozen=True, slots=True)
class _IndexedAttempt:
    signature: tuple[int, ...]
    started_at: datetime
    attempt_id: str
    summary: dict[str, Any] | None


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def content_digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _encode(data: dict[str, Any] | str) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False).encode()


def _compact(payload: dict[str, Any]) -> bytes:
    """Keep the redacted execution identity and outcome, even for a large error or input."""
    payload["omitted"] = "result"
    result = payload["result"]
    result.update(result=None, warnings=[_OMISSION_WARNING], evidence=[])
    if error := result["error"]:
        result["error"] = {
            key: error[key] for key in ("code", "retryable", "http_status", "execution_outcome", "retry_advice")
        }
        result["error"]["message"] = "Error detail omitted due to the journal byte limit"
    budget = min(MAX_EVIDENCE_BYTES, 128 * 1024)
    for metadata, key in ((result, "environment"), (result["error"], "code")):
        if metadata and len(_encode(metadata[key])) > budget // 8:
            metadata[key] = "[omitted]"
    encoded = _encode(payload)
    if len(encoded) > budget:
        payload.update(input={}, omitted="input_and_result")
        payload.pop("requested_input", None)
        encoded = _encode(payload)
    return encoded


class JournalCodec:
    """Shared canonical records, privacy limits and validation for local journals."""

    def __init__(self, directory: Path, *, redactor: Redactor | None = None) -> None:
        self.directory = directory.expanduser().absolute()
        self.redactor = redactor if redactor is not None else SecretRedactor()
        self._scope: EvidenceScope | None = None

    def _pending(
        self,
        operation_id: str,
        params: dict[str, Any],
        requested_input: dict[str, Any] | None,
        started_at: datetime | None,
    ) -> EvidenceRecord:
        record = EvidenceRecord(
            operation_id=operation_id,
            started_at=started_at or datetime.now(UTC),
            input=self.redactor.redact(params),
            requested_input=self.redactor.redact(requested_input) if requested_input is not None else None,
        )
        return self._record(record.payload(), record.attempt_id)

    def _completion(
        self, existing: EvidenceRecord, record: EvidenceRecord, result: CommandResult
    ) -> tuple[EvidenceRecord, bytes]:
        if existing.result is not None or existing != record:
            raise self._conflict_failure()
        if result.command not in {f"invoke {record.operation_id}", f"checkpoint {record.operation_id}"}:
            raise self._conflict_failure()
        # Redact serialized values, preserving protocol keys and retry enums
        # even if a registered secret happens to match one of them.
        public = CommandResult.model_validate(result.model_dump(mode="json", warnings="error"))
        completed = existing.model_copy(
            update={
                "operation_id": self.redactor.redact(existing.operation_id),
                "input": self.redactor.redact(existing.input),
                "requested_input": self.redactor.redact(existing.requested_input)
                if existing.requested_input is not None
                else None,
                "result": redact_command_result(public, self.redactor),
            }
        )
        payload = completed.payload()
        completed = self._record(payload, record.attempt_id)
        encoded = _encode(payload)
        if len(encoded) > MAX_EVIDENCE_BYTES:
            encoded = _compact(payload)
            completed = self._record(payload, record.attempt_id)
        if len(encoded) > MAX_EVIDENCE_BYTES:
            raise self._too_large_failure()
        return completed, encoded

    @staticmethod
    def _encode_new(data: dict[str, Any]) -> bytes:
        encoded = _encode(data)
        # A completion repeats the ID in its command. Reserve half the budget
        # for the run identity, trace, outcome and compact diagnostics.
        if len(encoded) > MAX_EVIDENCE_BYTES or len(_encode(data.get("operation_id", ""))) > MAX_EVIDENCE_BYTES // 4:
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "EVIDENCE_INPUT_TOO_LARGE",
                "Input or manifest exceeds the evidence journal byte limit",
                source="evidence",
                execution_outcome="not_sent",
            )
        return encoded

    def _attempt_id(self, attempt_id: str) -> str:
        if not isinstance(attempt_id, str) or not re.fullmatch(r"attempt_[0-9a-f]{32}", attempt_id):
            raise self._invalid_failure()
        return attempt_id

    @staticmethod
    def _check_page(limit: int, offset: int) -> None:
        if not 1 <= limit <= 100 or offset < 0:
            raise RuntimeFailure(ExitCode.INVALID_INPUT, "EVIDENCE_INPUT_INVALID", "Invalid evidence page bounds")

    def _decode_manifest(self, payload: dict[str, Any]) -> RunManifest:
        try:
            if not RunManifest.model_fields.keys() <= payload.keys():
                raise self._invalid_failure()
            manifest = RunManifest.model_validate(payload)
            if not re.fullmatch(r"case_[0-9a-f]{32}", manifest.case_id) or manifest.created_at.tzinfo is None:
                raise self._invalid_failure()
            if self._scope is not None:
                self._check_scope(manifest, self._scope)
            return manifest
        except (ValueError, TypeError) as error:
            raise self._invalid_failure() from error

    def _record(self, payload: dict[str, Any], attempt_id: str) -> EvidenceRecord:
        try:
            required = EvidenceRecord.model_fields.keys() - {"omitted", "requested_input"}
            if not isinstance(payload, dict) or not required <= payload.keys():
                raise self._invalid_failure()
            record = EvidenceRecord.model_validate(payload)
            if self._attempt_id(record.attempt_id) != attempt_id or record.started_at.tzinfo is None:
                raise self._invalid_failure()
            if not record.operation_id.strip():
                raise self._invalid_failure()
            if record.omitted and (record.result is None or record.result.result is not None):
                raise self._invalid_failure()
            if record.result is not None and record.result.command not in {
                f"invoke {record.operation_id}",
                f"checkpoint {record.operation_id}",
            }:
                raise self._invalid_failure()
            return record
        except (ValueError, TypeError) as error:
            raise self._invalid_failure() from error

    @contextmanager
    def _directory_descriptor(self) -> Iterator[int]:
        try:
            descriptor = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as error:
            raise self._invalid_failure() from error
        try:
            yield descriptor
        finally:
            with suppress(OSError):
                os.close(descriptor)

    @staticmethod
    def _check_scope(manifest: RunManifest, scope: EvidenceScope) -> None:
        if manifest.scope != scope:
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "EVIDENCE_SCOPE_MISMATCH",
                "run directory belongs to another product, profile or registry revision; use a new directory",
                source="evidence",
            )

    @staticmethod
    def _too_large_failure() -> RuntimeFailure:
        return RuntimeFailure(
            ExitCode.INVALID_INPUT,
            "EVIDENCE_TOO_LARGE",
            "Evidence file exceeds the journal byte limit. Inspect state before considering a retry.",
            source="evidence",
        )

    @staticmethod
    def _conflict_failure() -> RuntimeFailure:
        return RuntimeFailure(
            ExitCode.INVALID_INPUT,
            "EVIDENCE_ATTEMPT_CONFLICT",
            "attempt is already completed or mismatched",
            source="evidence",
        )

    @staticmethod
    def _io_failure() -> RuntimeFailure:
        return RuntimeFailure(
            ExitCode.ENVIRONMENT_UNAVAILABLE,
            "EVIDENCE_UNAVAILABLE",
            "local evidence could not be written; check directory access and free space",
            source="evidence",
        )

    @staticmethod
    def _invalid_failure() -> RuntimeFailure:
        return RuntimeFailure(
            ExitCode.INVALID_INPUT,
            "EVIDENCE_INVALID",
            "local evidence is missing or malformed",
            source="evidence",
        )


class RunStore(JournalCodec):
    """Private, local invocation journal; a pending attempt never means safe to retry.

    The manifest is immutable. Each invocation has its own atomically replaced file,
    so independent processes do not overwrite one shared list of steps.
    """

    def __init__(self, directory: Path, *, redactor: Redactor | None = None) -> None:
        super().__init__(directory, redactor=redactor)
        self._index: dict[str, _IndexedAttempt] = {}
        self._index_lock = Lock()

    def initialize(self, scope: EvidenceScope) -> RunManifest:
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            with self._directory_descriptor() as directory:
                # Concurrent file initializers may publish the same manifest. An
                # SQLite initializer exclusively reserves this directory instead.
                fcntl.flock(directory, fcntl.LOCK_SH | fcntl.LOCK_NB)
                try:
                    os.stat(SQLITE_NAME, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise self._invalid_failure()
                os.fchmod(directory, 0o700)
                manifest = RunManifest(scope=scope)
                try:
                    self._publish_new(directory, "manifest.json", manifest.model_dump(mode="json", warnings="error"))
                except FileExistsError:
                    manifest = self._manifest(directory)
                self._check_scope(manifest, scope)
            self._scope = scope.model_copy(deep=True)
            return manifest
        except OSError as error:
            raise self._io_failure() from error

    def manifest(self) -> RunManifest:
        with self._directory_descriptor() as directory:
            return self._manifest(directory)

    def begin(
        self,
        operation_id: str,
        params: dict[str, Any],
        *,
        requested_input: dict[str, Any] | None = None,
        started_at: datetime | None = None,
    ) -> EvidenceRecord:
        try:
            with self._directory_descriptor() as directory:
                self._manifest(directory)
                record = self._pending(operation_id, params, requested_input, started_at)
                name = self._record_path(record.attempt_id).name
                payload = record.payload()
                self._publish_new(directory, name, payload)
        except OSError as error:
            raise self._io_failure() from error
        except (ValueError, TypeError) as error:
            raise self._invalid_failure() from error
        return record

    def finish(self, record: EvidenceRecord, result: CommandResult) -> Path:
        path = self._record_path(record.attempt_id)
        try:
            with self._directory_descriptor() as directory:
                self._manifest(directory)
                # Lock the pending inode. A second finisher may already have opened it,
                # so check its identity again after acquiring the lock and before replacing it.
                with self._file_descriptor(directory, path.name) as descriptor:
                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                    current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                    opened = os.fstat(descriptor)
                    if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                        raise self._conflict_failure()
                    existing = self._record(self._read_descriptor(descriptor), record.attempt_id)
                    completed, encoded = self._completion(existing, record, result)
                    self._replace(directory, path.name, encoded)
                    if completed.omitted:
                        result.warnings.append(_OMISSION_WARNING)
        except OSError as error:
            raise self._io_failure() from error
        except (ValueError, TypeError) as error:
            raise self._invalid_failure() from error
        return path

    def reference(self, attempt_id: str) -> str:
        return str(self._record_path(attempt_id))

    def get(self, attempt_id: str) -> EvidenceRecord:
        name = self._record_path(attempt_id).name
        with self._directory_descriptor() as directory:
            self._manifest(directory)
            return self._record(self._read(directory, name), name.removesuffix(".json"))

    def _index_entry(self, directory: int, name: str) -> _IndexedAttempt:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise self._invalid_failure()
        if info.st_size > MAX_EVIDENCE_BYTES:
            raise self._too_large_failure()
        existing = self._index.get(name)
        if existing is not None and existing.signature == _signature(info):
            return existing
        # An atomic completion may replace the name between stat and open.
        # Associate the summary with the descriptor we actually decoded.
        with self._file_descriptor(directory, name) as descriptor:
            signature = _signature(os.fstat(descriptor))
            item = self._record(self._read_descriptor(descriptor), name.removesuffix(".json"))
        summary = item.summary()
        # Large metadata stays on disk. Recreate it only for selected entries.
        if len(_encode(summary)) > 16 * 1024:
            summary = None
        return _IndexedAttempt(signature, item.started_at, item.attempt_id, summary)

    def page(self, *, limit: int = 20, offset: int = 0, detail: bool = False) -> dict[str, Any]:
        self._check_page(limit, offset)
        try:
            with self._index_lock, self._directory_descriptor() as directory:
                self._manifest(directory)
                index = {}
                oversized = []
                for name in os.listdir(directory):
                    if not (name.startswith("attempt_") and name.endswith(".json")):
                        continue
                    try:
                        index[name] = self._index_entry(directory, name)
                    except RuntimeFailure as error:
                        if error.code != "EVIDENCE_TOO_LARGE":
                            raise
                        oversized.append(self._record_path(name.removesuffix(".json")).stem)
                # Publish only a complete index. Restarts, interrupted scans and
                # changes from other processes recover from authoritative files.
                self._index = index
                ordered = sorted(index.values(), key=lambda item: (item.started_at, item.attempt_id))
                attempts = []
                for entry in ordered[offset : offset + limit]:
                    if not detail and entry.summary is not None:
                        attempts.append(deepcopy(entry.summary))
                    else:
                        name = self._record_path(entry.attempt_id).name
                        item = self._record(self._read(directory, name), name.removesuffix(".json"))
                        attempts.append(item.detail() if detail else item.summary())
                page = {"attempts": attempts, "total": len(index), "offset": offset, "limit": limit}
                if oversized:
                    page["oversized_attempts"] = sorted(oversized)
                return page
        except (OSError, ValueError, TypeError) as error:
            raise self._invalid_failure() from error

    def records(self, *, oversized_attempts: list[str] | None = None) -> tuple[EvidenceRecord, ...]:
        """Read valid attempts. Recovery callers explicitly collect oversized IDs."""
        try:
            with self._directory_descriptor() as directory:
                self._manifest(directory)
                records = []
                for name in os.listdir(directory):
                    if not (name.startswith("attempt_") and name.endswith(".json")):
                        continue
                    try:
                        records.append(self._record(self._read(directory, name), name.removesuffix(".json")))
                    except RuntimeFailure as error:
                        if error.code != "EVIDENCE_TOO_LARGE" or oversized_attempts is None:
                            raise
                        # Never trust or parse the oversized contents, even for identity.
                        oversized_attempts.append(self._record_path(name.removesuffix(".json")).stem)
                if oversized_attempts:
                    oversized_attempts.sort()
            return tuple(sorted(records, key=lambda record: (record.started_at, record.attempt_id)))
        except (OSError, ValueError, TypeError) as error:
            raise self._invalid_failure() from error

    def _record_path(self, attempt_id: str) -> Path:
        return self.directory / f"{self._attempt_id(attempt_id)}.json"

    def _manifest(self, directory: int) -> RunManifest:
        return self._decode_manifest(self._read(directory, "manifest.json"))

    @classmethod
    @contextmanager
    def _file_descriptor(cls, directory: int, name: str) -> Iterator[int]:
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        except OSError as error:
            raise cls._invalid_failure() from error
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise cls._invalid_failure()
            yield descriptor
        finally:
            with suppress(OSError):
                os.close(descriptor)

    @classmethod
    def _publish_new(cls, directory: int, name: str, data: dict[str, Any]) -> None:
        encoded = cls._encode_new(data)
        temporary = f".{uuid.uuid4().hex}.tmp"
        try:
            cls._create(directory, temporary, encoded)
            # Unlike O_EXCL followed by writes to the public name, link publishes a
            # complete file without replacing a manifest created by another process.
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            try:
                os.fsync(directory)
            except OSError as error:
                if name.startswith("attempt_"):
                    raise PendingDurabilityFailure() from error
                raise
        finally:
            with suppress(OSError):
                os.unlink(temporary, dir_fd=directory)

    @classmethod
    def _replace(cls, directory: int, name: str, encoded: bytes) -> None:
        temporary = f".{uuid.uuid4().hex}.tmp"
        try:
            cls._create(directory, temporary, encoded)
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            # Publication is the commit point. A cleanup failure must not turn a
            # completed record into a reported failure, and leftover temps are ignored.
            with suppress(OSError):
                os.unlink(temporary, dir_fd=directory)

    @classmethod
    def _create(cls, directory: int, name: str, encoded: bytes) -> None:
        if len(encoded) > MAX_EVIDENCE_BYTES:
            raise cls._too_large_failure()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(name, flags, 0o600, dir_fd=directory)
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())

    @classmethod
    def _read(cls, directory: int, name: str) -> dict[str, Any]:
        with cls._file_descriptor(directory, name) as descriptor:
            return cls._read_descriptor(descriptor)

    @classmethod
    def _read_descriptor(cls, descriptor: int) -> dict[str, Any]:
        try:
            if os.fstat(descriptor).st_size > MAX_EVIDENCE_BYTES:
                raise cls._too_large_failure()
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                encoded = stream.read(MAX_EVIDENCE_BYTES + 1)
            if len(encoded) > MAX_EVIDENCE_BYTES:
                raise cls._too_large_failure()
            payload = json.loads(encoded)
            if not isinstance(payload, dict):
                raise ValueError("expected an object")
            return payload
        except (OSError, ValueError, TypeError, ValidationError) as error:
            raise cls._invalid_failure() from error
