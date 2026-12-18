from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from qa_runtime.contracts import CommandResult, ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.security import Redactor, SecretRedactor, redact_command_result

MAX_EVIDENCE_BYTES = 20_000_000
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


class RunStore:
    """Private, local invocation journal; a pending attempt never means safe to retry.

    The manifest is immutable. Each invocation has its own atomically replaced file,
    so independent processes do not overwrite one shared list of steps.
    """

    def __init__(self, directory: Path, *, redactor: Redactor | None = None) -> None:
        self.directory = directory.expanduser().absolute()
        self.redactor = redactor if redactor is not None else SecretRedactor()
        self._scope: EvidenceScope | None = None

    def initialize(self, scope: EvidenceScope) -> RunManifest:
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            with self._directory_descriptor() as directory:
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
                record = EvidenceRecord(
                    operation_id=operation_id,
                    started_at=started_at or datetime.now(UTC),
                    input=self.redactor.redact(params),
                    requested_input=self.redactor.redact(requested_input) if requested_input is not None else None,
                )
                name = self._record_path(record.attempt_id).name
                payload = record.payload()
                record = self._record(payload, name)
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
                    existing = self._record(self._read_descriptor(descriptor), path.name)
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
                    self._record(payload, path.name)
                    encoded = _encode(payload)
                    if len(encoded) > MAX_EVIDENCE_BYTES:
                        encoded = _compact(payload)
                        self._record(payload, path.name)
                    self._replace(directory, path.name, encoded)
                    if payload.get("omitted"):
                        result.warnings.append(_OMISSION_WARNING)
        except OSError as error:
            raise self._io_failure() from error
        except (ValueError, TypeError) as error:
            raise self._invalid_failure() from error
        return path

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
                        records.append(self._record(self._read(directory, name), name))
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
        if not isinstance(attempt_id, str) or not re.fullmatch(r"attempt_[0-9a-f]{32}", attempt_id):
            raise self._invalid_failure()
        return self.directory / f"{attempt_id}.json"

    def _manifest(self, directory: int) -> RunManifest:
        try:
            payload = self._read(directory, "manifest.json")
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

    def _record(self, payload: dict[str, Any], name: str) -> EvidenceRecord:
        try:
            required = EvidenceRecord.model_fields.keys() - {"omitted", "requested_input"}
            if not isinstance(payload, dict) or not required <= payload.keys():
                raise self._invalid_failure()
            record = EvidenceRecord.model_validate(payload)
            if self._record_path(record.attempt_id).name != name or record.started_at.tzinfo is None:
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
        temporary = f".{uuid.uuid4().hex}.tmp"
        try:
            cls._create(directory, temporary, encoded)
            # Unlike O_EXCL followed by writes to the public name, link publishes a
            # complete file without replacing a manifest created by another process.
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        finally:
            with suppress(OSError):
                os.unlink(temporary, dir_fd=directory)

    @classmethod
    def _replace(cls, directory: int, name: str, encoded: bytes) -> None:
        temporary = f".{uuid.uuid4().hex}.tmp"
        try:
            cls._create(directory, temporary, encoded)
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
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
