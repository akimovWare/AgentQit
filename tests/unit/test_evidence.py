from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from threading import Event

import pytest

from qa_runtime.adapters.sqlite_evidence import SQLiteStore
from qa_runtime.contracts import CommandResult, Correlation, ErrorItem, ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import MAX_EVIDENCE_BYTES, EvidenceRecord, EvidenceScope, RunStore, content_digest
from qa_runtime.security import SecretRedactor


@pytest.fixture(params=[RunStore, SQLiteStore])
def backend(request):
    """Shared conformance against the same journal interface and payloads."""
    return request.param


def _scope(**updates) -> EvidenceScope:
    return EvidenceScope(
        **{
            "product": "example",
            "profile": "qa",
            "profile_digest": content_digest({"account": "QA-ACCOUNT"}),
            "registry_digest": content_digest({"operation": "example.read"}),
            **updates,
        }
    )


def _result(operation_id: str = "example.read", *, checkpoint: bool = False, payload=None) -> CommandResult:
    return CommandResult.success(
        command=f"{'checkpoint' if checkpoint else 'invoke'} {operation_id}",
        run_id="run_test",
        environment="qa",
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
        duration_ms=1,
        result={"confirmed": True} if payload is None else payload,
    )


def test_private_store_keeps_redacted_input_and_complete_result(tmp_path: Path) -> None:
    redactor = SecretRedactor()
    redactor.register("canary-token")

    class RuntimeRedactor:
        def redact(self, value):
            return redactor.redact(value)

    store = RunStore(tmp_path / "run", redactor=RuntimeRedactor())
    manifest = store.initialize(_scope())
    record = store.begin("example.read", {"account": "QA-ACCOUNT", "password": "private", "note": "canary-token"})
    result = _result(payload={"message": "canary-token", "token": "another-private-value"})
    path = store.finish(record, result)

    assert store.manifest() == manifest
    assert stat.S_IMODE(store.directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((store.directory / "manifest.json").stat().st_mode) == 0o600
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    saved = RunStore(store.directory).records()[0]
    assert saved.input == {"account": "QA-ACCOUNT", "password": "***", "note": "***"}
    assert saved.result.result == {"message": "***", "token": "***"}
    assert result.result == {"message": "canary-token", "token": "another-private-value"}
    assert not list(store.directory.glob("*.tmp"))


def test_checkpoint_results_are_supported(backend, tmp_path: Path) -> None:
    store = backend(tmp_path)
    store.initialize(_scope())
    attempt = store.begin("example.read", {"external-id": "known-before-mutation"})
    store.finish(attempt, _result(checkpoint=True))
    assert store.records()[0].result.command == "checkpoint example.read"


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_encoded_completion_limit_includes_utf8_formatting_and_metadata(tmp_path, monkeypatch, delta):
    store = RunStore(tmp_path)
    store.initialize(_scope())
    pending = store.begin("example.read", {"id": "example"})
    result = _result(payload={"body": "🐈" * 500 + "\n"})
    result.correlation = Correlation(trace_id="trace", traceparent="parent")
    expected = pending.payload()
    expected["result"] = result.model_dump(mode="json")
    encoded = json.dumps(expected, ensure_ascii=False, sort_keys=True, indent=2).encode()
    monkeypatch.setattr("qa_runtime.evidence.MAX_EVIDENCE_BYTES", len(encoded) - delta)

    path = store.finish(pending, result)
    saved = store.records()[0]
    assert saved.input == pending.input
    assert saved.result.run_id == result.run_id and saved.result.correlation == result.correlation
    assert saved.result.status == result.status and saved.result.exit_code == result.exit_code
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    if delta <= 0:
        assert path.read_bytes() == encoded
        assert saved.omitted is None and not result.warnings
    else:
        assert path.stat().st_size < len(encoded)
        assert saved.omitted == "result" and saved.result.result is None
        assert saved.result.warnings == result.warnings and "omitted" in result.warnings[-1]
        assert result.result == {"body": "🐈" * 500 + "\n"}
        with pytest.raises(RuntimeFailure, match="already completed"):
            store.finish(pending, result)


def test_large_input_and_error_keep_outcome_and_retry_advice(tmp_path, monkeypatch):
    monkeypatch.setattr("qa_runtime.evidence.MAX_EVIDENCE_BYTES", 4096)
    redactor = SecretRedactor()
    redactor.register("http")
    redactor.register("retry")
    store = RunStore(tmp_path, redactor=redactor)
    store.initialize(_scope())
    attempt = store.begin("example.read", {"note": "x" * 3600})
    result = CommandResult.failure(
        command="invoke example.read",
        run_id="run_example",
        duration_ms=5,
        exit_code=ExitCode.ENVIRONMENT_UNAVAILABLE,
        status="timeout",
        error=ErrorItem(
            code="TIMEOUT",
            message="x" * 4000,
            details={"password": "private-canary"},
            http_status=503,
            execution_outcome="unknown",
            retry_advice="read_state_first",
        ),
    )
    result.warnings.append("w" * 4000)
    path = store.finish(attempt, result)
    saved = store.records()[0]
    assert saved.omitted == "input_and_result" and saved.input == {}
    assert saved.result.status == "timeout" and saved.result.exit_code == result.exit_code
    assert saved.result.error.code == "TIMEOUT" and saved.result.error.execution_outcome == "unknown"
    assert saved.result.error.retry_advice == "read_state_first"
    assert saved.result.error.http_status == 503
    assert "private-canary" not in path.read_text()
    assert result.error.details and len(result.warnings) == 2


def test_journal_reserves_room_for_operation_identity_and_bounds_free_form_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr("qa_runtime.evidence.MAX_EVIDENCE_BYTES", 4096)
    store = RunStore(tmp_path)
    store.initialize(_scope())
    with pytest.raises(RuntimeFailure) as caught:
        store.begin("界" * 680, {})
    assert caught.value.code == "EVIDENCE_INPUT_TOO_LARGE" and caught.value.execution_outcome == "not_sent"
    assert store.records() == ()

    attempt = store.begin("example.read", {})
    result = CommandResult.failure(
        command="invoke example.read",
        run_id="run_example",
        environment="x" * 4096,
        duration_ms=5,
        exit_code=ExitCode.ENVIRONMENT_UNAVAILABLE,
        error=ErrorItem(code="x" * 4096, message="large", execution_outcome="confirmed"),
    )
    store.finish(attempt, result)
    saved = store.records()[0]
    assert saved.omitted == "result" and saved.result.error.execution_outcome == "confirmed"
    assert saved.result.environment == saved.result.error.code == "[omitted]"


def test_existing_oversized_entry_is_reported_without_parsing_or_repair(tmp_path):
    store = RunStore(tmp_path)
    store.initialize(_scope())
    first = store.begin("example.read", {})
    bad = store.begin("example.read", {})
    last = store.begin("example.read", {})
    path = tmp_path / f"{bad.attempt_id}.json"
    with path.open("wb") as stream:
        stream.write(b"private-canary")
        stream.truncate(MAX_EVIDENCE_BYTES + 1)
    with pytest.raises(RuntimeFailure) as caught:
        store.records()
    assert caught.value.code == "EVIDENCE_TOO_LARGE"
    oversized = []
    assert store.records(oversized_attempts=oversized) == (first, last)
    assert oversized == [bad.attempt_id]
    assert path.stat().st_size == MAX_EVIDENCE_BYTES + 1


def test_begin_returns_the_canonical_persisted_input(backend, tmp_path: Path) -> None:
    store = backend(tmp_path)
    store.initialize(_scope())
    pending = store.begin("example.read", {"amount": Decimal("1.20"), "ids": ("one", "two")})

    assert pending == store.records()[0]
    store.finish(pending, _result())
    assert store.records()[0].input == {"amount": "1.20", "ids": ["one", "two"]}


def test_legacy_input_is_distinct_from_an_empty_request_and_both_views_are_redacted(backend, tmp_path):
    redactor = SecretRedactor()
    store = backend(tmp_path, redactor=redactor)
    store.initialize(_scope())
    legacy = store.begin("example.read", {"quantity": "3"})
    assert "requested_input" not in store.get(legacy.attempt_id).payload()
    store.finish(legacy, _result())
    store.begin("example.read", {"quantity": 3}, requested_input={})
    data = {"password": "private", "note": "later-secret"}
    pending = store.begin("example.read", data, requested_input=data)
    assert pending.input["password"] == pending.requested_input["password"] == "***"
    redactor.register("later-secret")
    store.finish(pending, _result())
    old, empty, saved = backend(tmp_path).records()
    assert old.requested_input is None and old.input == {"quantity": "3"}
    assert empty.requested_input == {} and empty.input == {"quantity": 3}
    assert saved.requested_input == saved.input == {"password": "***", "note": "***"}


def test_pending_attempt_survives_process_interruption(backend, tmp_path: Path) -> None:
    script = """
import os
import sys
from pathlib import Path
from qa_runtime.evidence import EvidenceScope, RunStore
from qa_runtime.adapters.sqlite_evidence import SQLiteStore
store = (RunStore if sys.argv[-1] == "RunStore" else SQLiteStore)(Path(sys.argv[1]))
store.initialize(EvidenceScope.model_validate_json(sys.argv[2]))
store.begin("example.read", {"external-id": "retain-this-id"})
os._exit(23)
"""
    process = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), _scope().model_dump_json(), backend.__name__],
        capture_output=True,
        check=False,
        # Start the crash deadline after the child signals readiness.
        timeout=60,
    )
    assert process.returncode == 23, process.stderr
    restored = backend(tmp_path)
    restored.initialize(_scope())
    assert len(restored.records()) == 1
    pending = restored.records()[0]
    assert pending.operation_id == "example.read"
    assert pending.input == {"external-id": "retain-this-id"}
    assert pending.result is None


@pytest.mark.parametrize("field", ["product", "profile", "profile_digest", "registry_digest"])
def test_scope_mismatch_is_rejected_without_an_attempt(backend, tmp_path: Path, field: str) -> None:
    store = backend(tmp_path)
    initial = store.initialize(_scope())
    original = {name: name.read_bytes() for name in tmp_path.iterdir()}
    with pytest.raises(RuntimeFailure) as caught:
        backend(tmp_path).initialize(_scope(**{field: "different"}))
    assert caught.value.code == "EVIDENCE_SCOPE_MISMATCH"
    assert {name: name.read_bytes() for name in tmp_path.iterdir()} == original
    assert store.manifest() == initial
    assert store.records() == ()


def test_changed_manifest_scope_is_checked_again_before_begin(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    store.initialize(_scope())
    manifest_path = tmp_path / "manifest.json"
    payload = json.loads(manifest_path.read_text())
    payload["scope"]["profile"] = "different"
    manifest_path.write_text(json.dumps(payload))
    with pytest.raises(RuntimeFailure) as caught:
        store.begin("example.read", {})
    assert caught.value.code == "EVIDENCE_SCOPE_MISMATCH"
    assert not list(tmp_path.glob("attempt_*.json"))


def test_manifest_is_published_only_after_the_complete_temporary_write(tmp_path: Path) -> None:
    partial_written = Event()
    continue_write = Event()

    class PausedStore(RunStore):
        @staticmethod
        def _create(directory, name, encoded):
            descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(encoded[:10])
                stream.flush()
                partial_written.set()
                assert continue_write.wait(5)
                stream.write(encoded[10:])
                stream.flush()
                os.fsync(stream.fileno())

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(PausedStore(tmp_path).initialize, _scope())
        try:
            assert partial_written.wait(5)
            assert not (tmp_path / "manifest.json").exists()
            published = RunStore(tmp_path).initialize(_scope())
            assert RunStore(tmp_path).manifest() == published
        finally:
            continue_write.set()
        assert first.result(timeout=5) == published


def test_concurrent_independent_attempts_do_not_overwrite_each_other(backend, tmp_path: Path) -> None:
    def invoke(index):
        store = backend(tmp_path)
        manifest = store.initialize(_scope())
        attempt = store.begin("example.read", {"index": index})
        store.finish(attempt, _result(payload={"index": index}))
        return manifest.case_id, attempt.attempt_id

    with ThreadPoolExecutor(max_workers=8) as pool:
        attempts = list(pool.map(invoke, range(24)))
    assert len({case_id for case_id, _ in attempts}) == 1
    assert len({attempt_id for _, attempt_id in attempts}) == 24
    records = backend(tmp_path).records()
    assert len(records) == 24
    assert {record.input["index"] for record in records} == set(range(24))
    assert all(record.result.result == record.input for record in records)
    assert list(records) == sorted(records, key=lambda record: (record.started_at, record.attempt_id))


def test_concurrent_finish_accepts_exactly_one_completion(backend, tmp_path: Path) -> None:
    store = backend(tmp_path)
    store.initialize(_scope())
    pending = store.begin("example.read", {})

    def finish(index):
        try:
            backend(tmp_path).finish(pending, _result(payload={"winner": index}))
            return index
        except RuntimeFailure as error:
            assert error.code == "EVIDENCE_ATTEMPT_CONFLICT"
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(finish, range(8)))
    winners = [winner for winner in outcomes if winner is not None]
    assert len(winners) == 1
    assert store.records()[0].result.result == {"winner": winners[0]}


@pytest.mark.parametrize("failure", ["write", "replace", "invalid-result"])
def test_failed_finish_leaves_the_existing_pending_record(tmp_path: Path, monkeypatch, failure: str) -> None:
    store = RunStore(tmp_path)
    store.initialize(_scope())
    pending = store.begin("example.read", {})
    path = tmp_path / f"{pending.attempt_id}.json"
    original = path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("private-canary-path")

    if failure == "write":
        monkeypatch.setattr(RunStore, "_create", fail)
    elif failure == "replace":
        monkeypatch.setattr(os, "replace", fail)
    result = _result()
    if failure == "invalid-result":
        result = result.model_copy(update={"duration_ms": "invalid-canary-value"})
    with pytest.raises(RuntimeFailure) as caught:
        store.finish(pending, result)
    assert caught.value.code in {"EVIDENCE_UNAVAILABLE", "EVIDENCE_INVALID"}
    assert "canary" not in str(caught.value)
    assert path.read_bytes() == original
    assert store.records() == (pending,)


@pytest.mark.parametrize("modified", ["input", "operation", "timestamp", "result-command", "completed"])
def test_finish_rejects_a_modified_or_completed_attempt(backend, tmp_path: Path, modified: str) -> None:
    store = backend(tmp_path)
    store.initialize(_scope())
    pending = store.begin("example.read", {"amount": 1})
    supplied = pending.model_copy(deep=True)
    result = _result()
    if modified == "input":
        supplied.input["amount"] = 2
    elif modified == "operation":
        supplied.operation_id = "other.read"
    elif modified == "timestamp":
        supplied.started_at = datetime(2020, 1, 1, tzinfo=UTC)
    elif modified == "result-command":
        result = _result("other.read")
    else:
        store.finish(pending, result)
    with pytest.raises(RuntimeFailure) as caught:
        store.finish(supplied, result)
    assert caught.value.code == "EVIDENCE_ATTEMPT_CONFLICT"


@pytest.mark.parametrize("payload", ["{", "[]", "{}", '{"schema_version":"unknown"}', "private-canary"])
def test_corrupt_manifest_is_a_normalized_failure(tmp_path: Path, payload: str) -> None:
    (tmp_path / "manifest.json").write_text(payload)
    store = RunStore(tmp_path)
    for action in (store.manifest, store.records, lambda: store.initialize(_scope()), lambda: store.begin("x", {})):
        with pytest.raises(RuntimeFailure) as caught:
            action()
        assert caught.value.code == "EVIDENCE_INVALID"
        assert "private-canary" not in str(caught.value)


@pytest.mark.parametrize("field", ["schema_version", "case_id", "created_at"])
def test_stored_manifest_must_not_regenerate_missing_identity(tmp_path: Path, field: str) -> None:
    store = RunStore(tmp_path)
    store.initialize(_scope())
    path = tmp_path / "manifest.json"
    payload = json.loads(path.read_text())
    del payload[field]
    path.write_text(json.dumps(payload))

    with pytest.raises(RuntimeFailure) as caught:
        store.manifest()
    assert caught.value.code == "EVIDENCE_INVALID"


@pytest.mark.parametrize("field", ["schema_version", "started_at", "input", "result"])
def test_stored_attempt_must_not_regenerate_missing_fields(tmp_path: Path, field: str) -> None:
    store = RunStore(tmp_path)
    store.initialize(_scope())
    pending = store.begin("example.read", {})
    path = tmp_path / f"{pending.attempt_id}.json"
    payload = json.loads(path.read_text())
    del payload[field]
    path.write_text(json.dumps(payload))

    with pytest.raises(RuntimeFailure) as caught:
        store.records()
    assert caught.value.code == "EVIDENCE_INVALID"


@pytest.mark.parametrize("corruption", ["id-mismatch", "bad-name", "malformed", "missing", "result-command"])
def test_invalid_attempt_files_are_rejected(tmp_path: Path, corruption: str) -> None:
    store = RunStore(tmp_path)
    store.initialize(_scope())
    record = store.begin("example.read", {})
    path = tmp_path / f"{record.attempt_id}.json"
    if corruption == "missing":
        path.unlink()
        action = partial(store.finish, record, _result())
    else:
        if corruption == "bad-name":
            path.rename(tmp_path / "attempt_bad.json")
        elif corruption == "malformed":
            path.write_text("private-canary")
        else:
            payload = json.loads(path.read_text())
            if corruption == "id-mismatch":
                payload["attempt_id"] = "attempt_" + "0" * 32
            else:
                payload["result"] = _result("other.read").model_dump(mode="json")
            path.write_text(json.dumps(payload))
        action = store.records
    with pytest.raises(RuntimeFailure) as caught:
        action()
    assert caught.value.code == "EVIDENCE_INVALID"
    assert "private-canary" not in str(caught.value)


def test_missing_manifest_and_invalid_record_id_are_safe(backend, tmp_path: Path) -> None:
    store = backend(tmp_path)
    for action in (store.manifest, store.records, lambda: store.begin("example.read", {})):
        with pytest.raises(RuntimeFailure) as caught:
            action()
        assert caught.value.code == "EVIDENCE_INVALID"
    invalid = EvidenceRecord(attempt_id="../../private-canary", operation_id="example.read")
    with pytest.raises(RuntimeFailure) as caught:
        store.finish(invalid, _result())
    assert caught.value.code == "EVIDENCE_INVALID"


@pytest.mark.parametrize("target", ["directory", "manifest", "attempt"])
def test_symlinks_are_rejected_without_changing_the_target(tmp_path: Path, target: str) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o755)
    linked = tmp_path / "linked"
    if target == "directory":
        linked.symlink_to(real, target_is_directory=True)
        before_mode = stat.S_IMODE(real.stat().st_mode)
        action = partial(RunStore(linked).initialize, _scope())
    else:
        store = RunStore(linked)
        store.initialize(_scope())
        path = linked / "manifest.json"
        if target == "attempt":
            record = store.begin("example.read", {})
            path = linked / f"{record.attempt_id}.json"
        original = path.read_bytes()
        outside = real / "target.json"
        path.rename(outside)
        path.symlink_to(outside)
        action = store.records if target == "manifest" else partial(store.finish, record, _result())
    with pytest.raises(RuntimeFailure) as caught:
        action()
    assert caught.value.code == "EVIDENCE_INVALID"
    if target == "directory":
        assert stat.S_IMODE(real.stat().st_mode) == before_mode
        assert list(real.iterdir()) == []
    else:
        assert outside.read_bytes() == original


def test_indexed_pages_preserve_order_offsets_and_detail(backend, tmp_path):
    store = backend(tmp_path)
    store.initialize(_scope())
    assert store.page() == {"attempts": [], "total": 0, "offset": 0, "limit": 20}
    instant = datetime(2026, 1, 1, tzinfo=UTC)
    records = [
        store.begin("example.read", {"n": n}, requested_input={"n": str(n)}, started_at=instant) for n in range(5)
    ]
    ids = sorted(item.attempt_id for item in records)
    pages = [store.page(limit=2, offset=offset) for offset in (0, 2, 4, 6)]
    assert [item["attempt_id"] for page in pages for item in page["attempts"]] == ids
    assert all(page["total"] == 5 for page in pages)
    assert pages[3]["attempts"] == []
    assert all(item["result"] is None for page in pages for item in page["attempts"])
    pages[0]["attempts"][0]["input_keys"].clear()
    assert store.page(limit=1)["attempts"][0]["input_keys"] == ["n"]
    first = store.get(ids[0])
    store.finish(first, _result())
    assert store.page(limit=1)["attempts"][0]["result"]["status"] == "success"
    assert store.page(limit=1, detail=True)["attempts"] == [store.get(ids[0]).payload()]
    assert store.page(offset=1, limit=2, detail=True)["attempts"] == [store.get(name).payload() for name in ids[1:3]]
    for bounds in ({"limit": 0}, {"limit": 101}, {"offset": -1}):
        with pytest.raises(RuntimeFailure, match="bounds"):
            store.page(**bounds)
    with pytest.raises(RuntimeFailure):
        store.get("../manifest")


def test_index_refresh_follows_cross_process_replace_and_append(backend, tmp_path):
    store = backend(tmp_path)
    store.initialize(_scope())
    original = store.begin("example.read", {"n": 0})
    assert store.page()["attempts"][0]["result"] is None
    script = """
from pathlib import Path
import sys
from qa_runtime.contracts import CommandResult
from qa_runtime.evidence import RunStore
from qa_runtime.adapters.sqlite_evidence import SQLiteStore
store = (RunStore if sys.argv[-1] == "RunStore" else SQLiteStore)(Path(sys.argv[1]))
record = store.get(sys.argv[2])
store.finish(record, CommandResult.model_validate_json(sys.argv[3]))
store.begin("example.read", {"n": 1})
"""
    subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(tmp_path),
            original.attempt_id,
            _result().model_dump_json(),
            backend.__name__,
        ],
        check=True,
        timeout=60,
    )
    page = store.page()
    assert page["total"] == 2
    assert page["attempts"][0]["result"]["status"] == "success"
    assert page["attempts"][1]["result"] is None
    assert backend(tmp_path).page() == page


def test_interrupted_refresh_recovers_and_revalidates_scope_and_storage(tmp_path, monkeypatch):
    store = RunStore(tmp_path)
    store.initialize(_scope())
    first = store.begin("example.read", {"n": 0})
    store.page()
    second = store.begin("example.read", {"n": 1})
    original = store._index_entry

    def interrupted(directory, name):
        entry = original(directory, name)
        if entry.attempt_id == second.attempt_id:
            raise OSError("interrupted")
        return entry

    with monkeypatch.context() as patch:
        patch.setattr(store, "_index_entry", interrupted)
        with pytest.raises(RuntimeFailure):
            store.page()
    assert store.page()["total"] == 2
    path = Path(store.reference(second.attempt_id))
    previous = path.read_bytes()
    path.write_bytes(b"!" * len(previous))
    with pytest.raises(RuntimeFailure):
        store.page(limit=1)
    path.write_bytes(previous)
    assert store.page()["total"] == 2
    path.unlink()
    path.symlink_to(store.reference(first.attempt_id))
    with pytest.raises(RuntimeFailure):
        store.page()
    path.unlink()
    assert store.page()["total"] == 1
    manifest = store.manifest().model_copy(update={"scope": _scope(profile="different")})
    (tmp_path / "manifest.json").write_text(manifest.model_dump_json())
    for fetch in (store.page, partial(store.get, first.attempt_id)):
        with pytest.raises(RuntimeFailure) as caught:
            fetch()
        assert caught.value.code == "EVIDENCE_SCOPE_MISMATCH"


def test_large_summary_metadata_is_loaded_only_for_the_selected_entry(tmp_path):
    store = RunStore(tmp_path)
    store.initialize(_scope())
    key = "x" * (17 * 1024)
    item = store.begin("example.read", {key: "secret-body"})
    summary = store.page()["attempts"][0]
    assert summary["input_keys"] == [key] and "secret-body" not in json.dumps(summary)
    assert store._index[f"{item.attempt_id}.json"].summary is None
    assert store.page(offset=1)["attempts"] == []


def test_interrupted_completion_and_recovery_share_one_pending_identity(backend, tmp_path):
    store = backend(tmp_path)
    manifest = store.initialize(_scope())
    pending = store.begin("example.read", {"id": 1})
    malformed = _result().model_copy(update={"duration_ms": "invalid-canary-value"})
    with pytest.raises(RuntimeFailure) as error:
        backend(tmp_path).finish(pending, malformed)
    assert error.value.code == "EVIDENCE_INVALID" and "canary" not in str(error.value)
    restored = backend(tmp_path)
    assert restored.initialize(_scope()) == manifest
    assert restored.get(pending.attempt_id) == pending
    assert restored.page()["attempts"] == [pending.summary()]
    restored.finish(pending, _result())
    assert len(store.records()) == 1
    assert store.get(pending.attempt_id).result.run_id == "run_test"


def test_shared_redaction_compaction_and_journal_isolation(backend, tmp_path, monkeypatch):
    monkeypatch.setattr("qa_runtime.evidence.MAX_EVIDENCE_BYTES", 4096)
    redactor = SecretRedactor()
    redactor.register("private-canary")
    journal = backend(tmp_path / "a", redactor=redactor)
    unrelated = backend(tmp_path / "b")
    journal.initialize(_scope())
    unrelated.initialize(_scope())
    with pytest.raises(RuntimeFailure) as rejected:
        journal.begin("example.read", {"note": "x" * 4096})
    assert rejected.value.code == "EVIDENCE_INPUT_TOO_LARGE"
    pending = journal.begin(
        "example.read",
        {"value": "private-canary", "token": "secret-token"},
        requested_input={"value": "private-canary"},
    )
    result = CommandResult.failure(
        command="invoke example.read",
        run_id="run_test",
        duration_ms=3,
        exit_code=ExitCode.ENVIRONMENT_UNAVAILABLE,
        error=ErrorItem(
            code="TIMEOUT",
            message="private-canary" * 1600,
            execution_outcome="unknown",
            retry_advice="read_state_first",
        ),
    )
    journal.finish(pending, result)
    assert result.warnings
    stored = journal.get(pending.attempt_id)
    assert stored.omitted == "result" and stored.result.error.execution_outcome == "unknown"
    assert stored.result.error.retry_advice == "read_state_first"
    assert stored.input == {"value": "***", "token": "***"}
    assert stored.requested_input == {"value": "***"}
    assert journal.page()["attempts"] == [stored.summary()]
    for item in journal.directory.iterdir():
        assert b"private-canary" not in item.read_bytes() and b"secret-token" not in item.read_bytes()
    for read in [partial(unrelated.get, pending.attempt_id), partial(unrelated.finish, pending, _result())]:
        with pytest.raises(RuntimeFailure):
            read()
    assert unrelated.records() == () and unrelated.page()["total"] == 0
