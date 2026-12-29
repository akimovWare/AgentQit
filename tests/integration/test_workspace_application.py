from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
import sys
from contextlib import aclosing, closing
from threading import Event
from unittest.mock import AsyncMock

import anyio
import httpx
import pytest
import yaml

from qa_runtime.adapters.httpx import HttpxAdapter
from qa_runtime.adapters.sqlite_evidence import SQLiteStore
from qa_runtime.application import WorkspaceApplication
from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import RunStore
from qa_runtime.handlers.http import HttpOperationHandler
from qa_runtime.models import HttpResult, ParameterDefinition
from qa_runtime.onboarding import build_setup_plan
from qa_runtime.workspace import Workspace

pytestmark = pytest.mark.anyio


def workspace(tmp_path, *, environment="qa", timeout=60, retry_unauthorized=None):
    document = {
        "apiVersion": "agentqit/v1",
        "name": "orders",
        "registry": ["operations.yaml"],
        "auth": {"token": {"kind": "bearer", "credentialRef": "orders/token"}},
        "limits": {"operationTimeoutSeconds": timeout},
    }
    (tmp_path / "agentqit.yaml").write_text(yaml.safe_dump(document))
    service = {"baseUrl": "https://orders.invalid", "authRef": "token"}
    if retry_unauthorized is not None:
        service["retryUnauthorized"] = retry_unauthorized
    (tmp_path / "profile.yaml").write_text(
        yaml.safe_dump(
            {
                "environment": environment,
                "services": {"orders": service},
                "credentials": {"provider": "env", "bindings": {"orders/token": "ORDERS_TOKEN"}},
            }
        )
    )
    (tmp_path / "operations.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "qa.runtime/v1",
                "kind": "OperationRegistry",
                "operations": [
                    {
                        "id": "orders.get",
                        "purpose": "Read an order",
                        "parameters": {
                            "id": {
                                "type": "integer",
                                "required": True,
                                "minimum": 1,
                                "location": "path",
                            }
                        },
                        "config": {"service": "orders", "method": "GET", "path": "/orders/{id}"},
                    },
                    {
                        "id": "orders.create",
                        "purpose": "Create an order",
                        "mutating": True,
                        "config": {"service": "orders", "method": "POST", "path": "/orders"},
                    },
                ],
            }
        )
    )
    return Workspace.load(tmp_path, env={})


async def test_plain_workspace_needs_no_installed_plugin_and_plan_reads_no_secrets(tmp_path):
    ws = workspace(tmp_path)
    app = WorkspaceApplication(ws, env={})
    assert app.list_operations("get", limit=1)["operations"][0]["id"] == "orders.get"
    assert app.describe_operation("orders.get")["parameters"]["id"]["type"] == "integer"
    result = await app.plan("orders.get", {"id": 3})
    assert result.exit_code == 0 and result.result["network_checked"] is False
    assert (await app.plan("orders.get", {"id": 0})).exit_code == 2
    requirements = build_setup_plan(ws.plugin, ws.registry, ["orders.get"], profile=ws.profile)
    assert requirements.requirements["credentialProvider"] == "env"
    assert requirements.requirements["credentialBindings"] == {"orders/token": "ORDERS_TOKEN"}
    assert requirements.requirements["credentialsChecked"] is False


async def test_execution_auth_redaction_and_mutation_gate_share_the_runtime(tmp_path):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(500, json={"echo": request.headers["authorization"], "id": 3})

    app = WorkspaceApplication(
        workspace(tmp_path),
        env={"ORDERS_TOKEN": "synthetic-private-token"},
        mutations_allowed=True,
        http_factory=lambda: HttpxAdapter(httpx.AsyncClient(transport=httpx.MockTransport(handle))),
    )
    blocked = await app.invoke("orders.create", {})
    assert blocked.exit_code == 7 and not calls
    result = await app.invoke("orders.get", {"id": 3})
    assert result.exit_code == 0 and result.result["status_code"] == 500
    assert "synthetic-private-token" not in result.model_dump_json()
    assert calls[0].url.path == "/orders/3"
    result = await app.invoke("orders.create", {}, allow_mutation=True)
    assert result.exit_code == 0 and len(calls) == 2
    await app.aclose()
    assert (await app.invoke("orders.get", {"id": 3})).error.code == "APPLICATION_CLOSED"


@pytest.mark.parametrize(("retry", "attempts"), [(None, 2), (True, 2), (False, 1)])
async def test_invoke_retries_unauthorized_idempotent_post_per_service(tmp_path, retry, attempts):
    ws = workspace(tmp_path, retry_unauthorized=retry)
    ws.registry.get("orders.create").parameters["key"] = ParameterDefinition(
        type="string", location="header", name="Idempotency-Key"
    )
    port = AsyncMock()
    port.send.return_value = HttpResult(status_code=401)
    app = WorkspaceApplication(ws, env={"ORDERS_TOKEN": "synthetic"}, http_factory=lambda: port, mutations_allowed=True)
    async with aclosing(app):
        result = await app.invoke("orders.create", {"key": "order-1"}, allow_mutation=True)
    assert result.exit_code == 0 and result.result["status_code"] == 401
    sent = [call.args[0] for call in port.send.await_args_list]
    assert [(r.method, r.headers["Idempotency-Key"]) for r in sent] == [("POST", "order-1")] * attempts


class RecordingPort:
    def __init__(self):
        self.calls = []
        self.closed = 0
        self.started = anyio.Event()
        self.hang = self.timeout = False

    async def send(self, request, context):
        self.calls.append((request, context))
        self.started.set()
        if self.hang:
            await anyio.sleep_forever()
        if self.timeout:
            raise RuntimeFailure(
                ExitCode.ENVIRONMENT_UNAVAILABLE,
                "HTTP_TIMEOUT",
                "HTTP request timed out",
                source="http",
                retryable=True,
            )
        return HttpResult(status_code=201, body={"id": "order-example"})

    async def aclose(self):
        self.closed += 1


@pytest.fixture
async def recorded_session(tmp_path, request):
    port = RecordingPort()
    app = WorkspaceApplication(
        workspace(tmp_path),
        env={"ORDERS_TOKEN": "synthetic"},
        http_factory=lambda: port,
        mutations_allowed=True,
    )
    app.sessions.settings.evidence_backend = getattr(request, "param", "file")
    try:
        yield app, port, (await app.open_session()).result["session_id"]
    finally:
        await app.aclose()


def assert_execution_identity(app, port, sid, result):
    ((request, context),) = port.calls
    (attempt,) = app.sessions.evidence(sid, detail=True)["attempts"]
    saved = attempt["result"]
    assert result.schema_version == saved["schema_version"] == "1.0"
    assert context.session_id == sid and port.closed == 1
    assert context.run_id == result.run_id == saved["run_id"]
    assert context.environment == result.environment == saved["environment"] == "qa"
    assert context.trace_id == result.correlation.trace_id == saved["correlation"]["trace_id"]
    assert request.headers["traceparent"] == context.traceparent == result.correlation.traceparent
    assert saved["correlation"]["traceparent"] == context.traceparent
    assert saved["status"] == result.status and saved["exit_code"] == result.exit_code
    assert saved["error"] == (result.error.model_dump(mode="json") if result.error else None)


@pytest.mark.parametrize("recorded_session", ["file", "sqlite"], indirect=True)
async def test_overall_budget_records_uncertain_write_and_closes_resources(recorded_session):
    app, port, sid = recorded_session
    # Allow the pending record to reach durable storage on slower CI disks.
    # A deadline during publication is a separate not_sent case tested below.
    app.workspace.manifest.limits.operation_timeout_seconds = 1.0
    port.hang = True
    result = await app.invoke("orders.create", {}, allow_mutation=True, session_id=sid)
    assert result.status == "timeout" and result.exit_code == 4
    assert result.error.code == "OPERATION_TIMEOUT"
    assert result.error.execution_outcome == "unknown"
    assert result.error.retry_advice == "read_state_first"
    assert result.error.retryable is False
    assert_execution_identity(app, port, sid, result)


async def test_handler_timeout_preserves_its_own_error_and_identity(recorded_session):
    app, port, sid = recorded_session
    port.timeout = True
    result = await app.invoke("orders.create", {}, allow_mutation=True, session_id=sid)
    assert result.status == "timeout" and result.error.code == "HTTP_TIMEOUT"
    assert result.error.execution_outcome == "unknown" and not result.error.retryable
    assert_execution_identity(app, port, sid, result)


async def test_success_preserves_execution_identity(recorded_session):
    app, port, sid = recorded_session
    result = await app.invoke("orders.create", {}, allow_mutation=True, session_id=sid)
    assert result.status == "success" and result.result["status_code"] == 201
    assert_execution_identity(app, port, sid, result)


async def test_mutation_rejected_before_dispatch_is_recorded_as_not_sent(recorded_session):
    app, port, sid = recorded_session
    result = await app.invoke("orders.create", {}, session_id=sid)
    assert result.status == "blocked" and result.error.execution_outcome == "not_sent"
    assert not port.calls and port.closed == 1
    (attempt,) = app.sessions.evidence(sid, detail=True)["attempts"]
    assert attempt["result"]["run_id"] == result.run_id
    assert attempt["result"]["error"]["execution_outcome"] == "not_sent"


@pytest.mark.parametrize("checkpoint", [False, True])
async def test_rejected_preparation_consumes_session_operation_limit(recorded_session, checkpoint):
    app, port, sid = recorded_session
    app.sessions.settings.max_operations = 1
    if checkpoint:
        rejected = await app.capture("orders.get", session_id=sid)
        assert rejected.error.code == "CHECKPOINT_UNSUPPORTED"
    else:
        rejected = await app.invoke("orders.get", {"id": 0}, session_id=sid)
        assert rejected.error.code == "INVALID_PARAM"
    assert rejected.error.execution_outcome == "not_sent"
    blocked = await app.invoke("orders.get", {"id": 1}, session_id=sid)
    assert blocked.error.code == "SESSION_OPERATION_LIMIT" and not port.calls
    (attempt,) = app.sessions.evidence(sid, detail=True)["attempts"]
    assert attempt["requested_input"] == ({} if checkpoint else {"id": 0})
    assert attempt["input"] == {} and attempt["result"]["error"]["execution_outcome"] == "not_sent"


async def test_workspace_evidence_precedes_credential_substitution(tmp_path, monkeypatch):
    workspace(tmp_path)
    profile = tmp_path / "profile.yaml"
    profile.write_text(profile.read_text() + 'defaults: {warehouse: "7"}\n')
    catalog = tmp_path / "operations.yaml"
    registry = yaml.safe_load(catalog.read_text())
    registry["operations"][1]["parameters"] = {
        "quantity": {"type": "integer", "default": 3, "location": "body"},
        "warehouse": {"type": "integer", "location": "body"},
        "reference": {"type": "string", "location": "credential-body"},
    }
    catalog.write_text(yaml.safe_dump(registry))
    received, pending = [], []

    class Handler(HttpOperationHandler):
        async def execute(self, plan, params, context):
            received.append(dict(params))
            pending.append(app.sessions.evidence(context.session_id, detail=True)["attempts"][-1])
            return await super().execute(plan, params, context)

    monkeypatch.setattr("qa_runtime.handlers.http.HttpOperationHandler", Handler)
    port = RecordingPort()
    app = WorkspaceApplication(
        Workspace.load(tmp_path),
        env={"ORDERS_TOKEN": "synthetic-private-token"},
        http_factory=lambda: port,
        mutations_allowed=True,
    )
    try:
        sid = (await app.open_session()).result["session_id"]
        inputs = {"reference": "orders/token", "quantity": "3"}
        result = await app.invoke("orders.create", inputs, allow_mutation=True, session_id=sid)
        assert result.exit_code == 0
        assert received == [{"quantity": 3, "warehouse": 7, "reference": "orders/token"}]
        assert pending[0]["requested_input"] == inputs and pending[0]["input"] == received[0]
        assert pending[0]["result"] is None
        assert port.calls[0][0].json_body["reference"] == "synthetic-private-token"
        (saved,) = app.sessions.evidence(sid, detail=True)["attempts"]
        assert saved["input"] == received[0] and saved["requested_input"] == inputs
        assert "synthetic-private-token" not in json.dumps(saved)
    finally:
        await app.aclose()


@pytest.mark.parametrize("recorded_session", ["file", "sqlite"], indirect=True)
async def test_external_cancellation_keeps_a_pending_attempt_and_releases_session(recorded_session):
    app, port, sid = recorded_session
    port.hang = True

    async def invoke():
        with pytest.raises(anyio.get_cancelled_exc_class()):
            await app.invoke("orders.create", {}, allow_mutation=True, session_id=sid)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(invoke)
        with anyio.fail_after(5):
            await port.started.wait()
        tasks.cancel_scope.cancel()
    assert len(port.calls) == port.closed == 1
    (attempt,) = app.sessions.evidence(sid, detail=True)["attempts"]
    assert attempt["result"] is None
    assert (await app.close_session(sid)).exit_code == 0


async def test_environment_source_missing_value_does_not_send_request(tmp_path):
    calls = []
    app = WorkspaceApplication(
        workspace(tmp_path),
        env={},
        http_factory=lambda: HttpxAdapter(httpx.AsyncClient(transport=httpx.MockTransport(lambda r: calls.append(r)))),
    )
    result = await app.invoke("orders.get", {"id": 3})
    assert result.exit_code == 5 and calls == []


async def test_manifest_paths_cannot_escape_the_workspace(tmp_path):
    workspace(tmp_path)
    (tmp_path / "agentqit.yaml").write_text(
        json.dumps(
            {
                "apiVersion": "agentqit/v1",
                "name": "orders",
                "profile": "../outside.yaml",
            }
        )
    )
    with pytest.raises(RuntimeFailure) as caught:
        Workspace.load(tmp_path)
    assert caught.value.code == "WORKSPACE_PATH_OUTSIDE_ROOT"


async def test_caller_cannot_enable_mutation_when_the_host_has_not_granted_it(tmp_path):
    app = WorkspaceApplication(workspace(tmp_path), env={"ORDERS_TOKEN": "synthetic"})
    result = await app.invoke("orders.create", {}, allow_mutation=True)
    assert result.exit_code == 7 and result.status == "blocked"
    assert result.error.code == "HOST_MUTATION_BLOCKED"
    assert result.error.execution_outcome == "not_sent"


@pytest.mark.parametrize("auth_mode", ["session", "token-env"])
async def test_vault_workspace_plan_is_lazy_and_execution_uses_the_selected_environment(tmp_path, auth_mode):
    workspace(tmp_path)
    profile_path = tmp_path / "profile.yaml"
    profile = yaml.safe_load(profile_path.read_text())
    profile["credentials"] = {
        "provider": "vault-cli",
        "address": "https://vault.invalid",
        "authMode": auth_mode,
        "bindings": {"orders/token": {"mount": "team", "path": "qa/orders", "field": "api-token"}},
    }
    profile_path.write_text(yaml.safe_dump(profile))
    marker = tmp_path / "vault-called"
    executable = tmp_path / "vault"
    expected_token = "synthetic-vault-session" if auth_mode == "token-env" else None
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('called')\n"
        "assert sys.argv[1:3] == ['kv', 'get']\n"
        "assert '-field=api-token' in sys.argv\n"
        f"assert os.environ.get('VAULT_TOKEN') == {expected_token!r}\n"
        "sys.stdout.write('synthetic-vault-secret')\n"
    )
    executable.chmod(0o700)
    sent = []

    def handle(request):
        sent.append(request)
        return httpx.Response(200, json={"echo": request.headers["authorization"]})

    app = WorkspaceApplication(
        Workspace.load(tmp_path),
        env={"PATH": str(tmp_path) + os.pathsep + os.defpath, "VAULT_TOKEN": "synthetic-vault-session"},
        http_factory=lambda: HttpxAdapter(httpx.AsyncClient(transport=httpx.MockTransport(handle))),
    )
    try:
        planned = await app.plan("orders.get", {"id": 3})
        assert planned.exit_code == 0 and planned.result["network_checked"] is False
        assert not marker.exists() and sent == []
        observed = await app.invoke("orders.get", {"id": 3})
        assert observed.exit_code == 0 and observed.result["status_code"] == 200
        assert marker.exists() and len(sent) == 1
        assert sent[0].headers["authorization"] == "Bearer synthetic-vault-secret"
        assert "synthetic-vault-secret" not in observed.model_dump_json()
    finally:
        await app.aclose()


@pytest.mark.parametrize("cancel", ["task", "worker_failure", "scope", "deadline"])
@pytest.mark.parametrize("recorded_session", ["file", "sqlite"], indirect=True)
async def test_stalled_pending_write_never_dispatches_after_cancellation(recorded_session, monkeypatch, cancel):
    app, port, sid = recorded_session
    store = app.sessions._lookup(sid).journal
    entered, release = Event(), Event()
    begin = store.begin

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        if cancel == "worker_failure":
            raise OSError("failed after cancellation")
        return begin(*args, **kwargs)

    monkeypatch.setattr(store, "begin", delayed)
    app.sessions.settings.max_operations = 1
    if cancel == "deadline":
        app.workspace.manifest.limits.operation_timeout_seconds = 0.05
    scope = anyio.CancelScope()

    async def invoke():
        with scope:
            return await app.invoke("orders.create", {}, allow_mutation=True, session_id=sid)

    task = asyncio.create_task(invoke())
    try:
        assert await anyio.to_thread.run_sync(entered.wait, 3)
        assert not port.calls and not task.done()
        denied = await app.invoke("orders.create", {}, allow_mutation=True, session_id=sid)
        assert denied.error.code == "SESSION_OPERATION_LIMIT" and not port.calls
        if cancel in {"task", "worker_failure"}:
            task.cancel()
        elif cancel == "scope":
            scope.cancel()
        else:
            await anyio.sleep(0.08)
        await anyio.sleep(0)
        assert not task.done() and not port.calls
    finally:
        release.set()
    if cancel in {"task", "worker_failure"}:
        with pytest.raises(asyncio.CancelledError):
            await task
    elif cancel == "scope":
        assert await task is None
    else:
        result = await task
        assert result.error.code == "OPERATION_TIMEOUT" and result.error.execution_outcome == "not_sent"
    assert not port.calls
    if cancel == "worker_failure":
        assert store.records() == ()
        assert app.sessions._lookup(sid).operation_count == 0
    else:
        assert app.sessions._lookup(sid).operation_count == 1
        (record,) = store.records()
        if cancel == "deadline":
            assert record.result.error.execution_outcome == "not_sent"
        else:
            assert record.result is None
    assert (await app.close_session(sid)).exit_code == 0


async def test_pending_directory_sync_failure_blocks_transport(recorded_session, monkeypatch):
    app, port, sid = recorded_session
    original = os.fsync

    def fail_directory(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("directory sync failed")
        original(descriptor)

    monkeypatch.setattr(os, "fsync", fail_directory)
    result = await app.invoke("orders.create", {}, allow_mutation=True, session_id=sid)
    assert result.error.execution_outcome == "not_sent" and not port.calls
    session = app.sessions._lookup(sid)
    assert len(session.journal.records()) == session.operation_count == 1


async def test_other_session_progresses_while_pending_worker_is_stalled(recorded_session, monkeypatch):
    app, port, sid = recorded_session
    other = (await app.open_session()).result["session_id"]
    store = app.sessions._lookup(sid).journal
    begin = store.begin
    entered, release = Event(), Event()

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return begin(*args, **kwargs)

    monkeypatch.setattr(store, "begin", delayed)
    first = asyncio.create_task(app.invoke("orders.create", {}, allow_mutation=True, session_id=sid))
    try:
        assert await anyio.to_thread.run_sync(entered.wait, 3)
        result = await app.invoke("orders.get", {"id": 3}, session_id=other)
        assert result.exit_code == 0 and not first.done()
        assert [context.session_id for _, context in port.calls] == [other]
    finally:
        release.set()
    assert (await first).exit_code == 0
    assert [context.session_id for _, context in port.calls] == [other, sid]


async def test_nested_caller_input_cannot_change_while_pending_is_written(recorded_session, monkeypatch):
    app, port, sid = recorded_session
    app.workspace.registry.get("orders.create").parameters["order"] = ParameterDefinition(
        type="object", location="body"
    )
    store = app.sessions._lookup(sid).journal
    begin = store.begin
    entered, release = Event(), Event()

    def delayed(*args, **kwargs):
        record = begin(*args, **kwargs)
        entered.set()
        assert release.wait(5)
        return record

    monkeypatch.setattr(store, "begin", delayed)
    params = {"order": {"item": {"quantity": 1}}}
    task = asyncio.create_task(app.invoke("orders.create", params, allow_mutation=True, session_id=sid))
    try:
        assert await anyio.to_thread.run_sync(entered.wait, 3)
        params["order"]["item"]["quantity"] = 5
        assert not port.calls
    finally:
        release.set()
    assert (await task).exit_code == 0
    assert port.calls[0][0].json_body == store.records()[0].input == {"order": {"item": {"quantity": 1}}}


async def test_session_open_reserves_one_slot_and_releases_it_after_failed_initialization(tmp_path, monkeypatch):
    app = WorkspaceApplication(workspace(tmp_path))
    app.sessions.settings.max_total = 1
    entered, release = Event(), Event()

    def delayed(*args):
        entered.set()
        assert release.wait(5)
        raise RunStore._io_failure()

    try:
        with monkeypatch.context() as patch:
            patch.setattr(RunStore, "initialize", delayed)
            opening = asyncio.create_task(app.open_session())
            try:
                assert await anyio.to_thread.run_sync(entered.wait, 3)
                assert not opening.done()
                assert (await app.open_session()).error.code == "SESSION_LIMIT"
            finally:
                release.set()
            assert (await opening).error.code == "EVIDENCE_UNAVAILABLE"
        assert (await app.open_session()).exit_code == 0
    finally:
        await app.aclose()


@pytest.mark.parametrize("recorded_session", ["file", "sqlite"], indirect=True)
async def test_finish_worker_completes_before_cancelled_cleanup(recorded_session, monkeypatch):
    app, port, sid = recorded_session
    store = app.sessions._lookup(sid).journal
    entered, release = Event(), Event()
    finish = store.finish

    def delayed(*args):
        entered.set()
        assert release.wait(5)
        return finish(*args)

    monkeypatch.setattr(store, "finish", delayed)
    task = asyncio.create_task(app.invoke("orders.create", {}, allow_mutation=True, session_id=sid))
    try:
        assert await anyio.to_thread.run_sync(entered.wait, 3)
        assert len(port.calls) == 1 and not port.closed
        task.cancel()
        await anyio.sleep(0)
        assert not task.done() and not port.closed
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.records()[0].result.result["body"]["id"] == "order-example"
    assert len(port.calls) == port.closed == 1


@pytest.mark.parametrize("recorded_session", ["sqlite"], indirect=True)
async def test_sqlite_contention_never_dispatches_and_preserves_known_completion(recorded_session):
    app, port, sid = recorded_session
    session = app.sessions._lookup(sid)
    journal = session.journal
    assert isinstance(journal, SQLiteStore)
    with closing(sqlite3.connect(journal.path, autocommit=True)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        denied = await app.invoke("orders.create", {}, allow_mutation=True, session_id=sid)
        assert denied.error.code == "EVIDENCE_BUSY" and denied.error.execution_outcome == "not_sent"
        assert not port.calls and journal.records() == () and session.operation_count == 0
        writer.execute("ROLLBACK")
        send = port.send

        async def blocked_completion(request, context):
            assert SQLiteStore(journal.directory).records()[0].result is None
            writer.execute("BEGIN IMMEDIATE")
            return await send(request, context)

        port.send = blocked_completion
        result = await app.invoke("orders.create", {}, allow_mutation=True, session_id=sid)
        assert result.exit_code == 0 and result.result["body"]["id"] == "order-example"
        assert not result.evidence and "completion failed" in result.warnings[0]
        assert len(port.calls) == session.operation_count == 1
        writer.execute("ROLLBACK")
    assert journal.records()[0].result is None


@pytest.mark.parametrize("recorded_session", ["sqlite"], indirect=True)
async def test_cancel_during_sqlite_lock_wait_drains_connection_without_dispatch(recorded_session, monkeypatch):
    app, port, sid = recorded_session
    session = app.sessions._lookup(sid)
    journal = session.journal
    started = Event()
    connect = sqlite3.connect
    connections = []

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        connections.append(db)
        db.set_trace_callback(lambda sql: started.set() if sql == "BEGIN IMMEDIATE" else None)
        return db

    with closing(connect(journal.path, autocommit=True)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", traced)
            patch.setattr("qa_runtime.adapters.sqlite_evidence._BUSY_SECONDS", 5)
            task = asyncio.create_task(app.invoke("orders.create", {}, allow_mutation=True, session_id=sid))
            try:
                assert await anyio.to_thread.run_sync(started.wait, 3)
                task.cancel()
                await asyncio.sleep(0)
                assert not port.calls and not task.done()
            finally:
                writer.execute("ROLLBACK")
            with pytest.raises(asyncio.CancelledError):
                await task
    assert session.operation_count == 1 and not port.calls
    assert session.active_calls == 0 and port.closed == 1
    assert len(connections) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        _ = connections[0].in_transaction
    assert SQLiteStore(journal.directory).records()[0].result is None


async def test_explicit_sqlite_selection_and_local_recovery_leave_file_history_unchanged(tmp_path):
    from typer.testing import CliRunner

    from qa_cli.app import app as cli

    ws = workspace(tmp_path)
    assert ws.manifest.sessions.evidence_backend == "file"
    file_app = WorkspaceApplication(ws, env={})
    try:
        first = (await file_app.open_session()).result
        history = file_app.sessions._lookup(first["session_id"]).journal.directory
        original = (history / "manifest.json").read_bytes()
    finally:
        await file_app.aclose()
    manifest = tmp_path / "agentqit.yaml"
    data = yaml.safe_load(manifest.read_text())
    data["sessions"] = {"evidenceBackend": "unknown"}
    manifest.write_text(yaml.safe_dump(data))
    with pytest.raises(RuntimeFailure):
        Workspace.load(tmp_path)
    data["sessions"] = {"evidenceBackend": "sqlite"}
    manifest.write_text(yaml.safe_dump(data))
    app = WorkspaceApplication(Workspace.load(tmp_path), env={"ORDERS_TOKEN": "synthetic"}, http_factory=RecordingPort)
    try:
        session = (await app.open_session()).result
        sid = session["session_id"]
        result = await app.invoke("orders.get", {"id": 3}, session_id=sid)
        assert result.exit_code == 0 and result.evidence[0].startswith("attempt_")
        store = app.sessions._lookup(sid).journal
        store.begin("orders.create", {"password": "private-canary"})
        assert isinstance(store, SQLiteStore)
    finally:
        await app.aclose()
    for full in [[], ["--full"]]:
        shown = CliRunner().invoke(cli, ["run", "show", "--run-dir", session["journal"], *full])
        assert shown.exit_code == 0 and not shown.stderr and "private-canary" not in shown.stdout
        assert str(tmp_path) not in shown.stdout
        evidence = json.loads(shown.stdout)["result"]
        assert evidence["pending_count"] == 1
        completed, pending = evidence["attempts"]
        assert completed["attempt_id"] == result.evidence[0]
        assert pending["input"] == {"password": "***"}
        if full:
            assert completed["result"] == result.model_dump(mode="json")
        else:
            assert completed["evidence"] == result.evidence[0]
    assert (history / "manifest.json").read_bytes() == original
    assert not list(history.glob("*.sqlite3"))
