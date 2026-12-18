"""Consumer-facing Python API exercised against a frozen upstream-free workspace."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import anyio
import pytest

from qa_runtime.api import (
    API_VERSION,
    AgentQit,
    CommandResult,
    ExitCode,
    OperationDefinition,
    OperationPage,
    ParameterDefinition,
    ResultStatus,
    RuntimeFailure,
)
from qa_runtime.models import HttpResult

pytestmark = pytest.mark.anyio
_ENV = {"AGENTQIT_COMPATIBILITY_TOKEN": "synthetic-private"}
_INPUT = {"itemId": "sample"}


@pytest.fixture
def workspace(tmp_path):
    return shutil.copytree(Path(__file__).parents[1] / "fixtures/compatibility/v1", tmp_path / "example")


class Port:
    def __init__(self):
        self.calls = []
        self.closes = 0

    async def send(self, request, context):
        self.calls.append((request, context))
        return HttpResult(status_code=200, body={"echo": request.headers["Authorization"]})

    async def aclose(self):
        self.closes += 1


async def test_typed_offline_discovery_is_detached_and_does_not_need_credentials(workspace):
    assert API_VERSION == "qa.python/v1"
    port = Port()
    client = AgentQit(str(workspace / "agentqit.yaml"), env={}, http_factory=lambda: port)
    with pytest.raises(RuntimeError):
        await client.search()
    async with client:
        page = await client.search("items", limit=1)
        assert isinstance(page, OperationPage) and page.total == 2 and page.operations[0].mutating
        description = await client.describe("items.get")
        assert isinstance(description, OperationDefinition)
        assert isinstance(description.parameters["itemId"], ParameterDefinition)
        assert description.parameters["itemId"].required
        description.parameters["itemId"].required = False
        assert (await client.describe("items.get")).parameters["itemId"].required
        with pytest.raises(RuntimeFailure) as invalid:
            await client.search(limit=101)
        assert invalid.value.code == "DISCOVERY_INPUT_INVALID"
        with pytest.raises(RuntimeFailure) as unknown:
            await client.describe("unavailable")
        assert unknown.value.code == "UNKNOWN_OPERATION"
        assert not port.calls and not port.closes
        result = await client.plan("items.get", _INPUT)
        assert isinstance(result, CommandResult) and result.status == ResultStatus.SUCCESS
        assert result.result["input"] == _INPUT and result.result["network_checked"] is False
    assert not port.calls and port.closes == 1
    assert not (workspace / ".agentqit").exists()
    with pytest.raises(RuntimeError):
        async with client:
            pytest.fail("a closed owner was reused")


@pytest.mark.parametrize("backend", ["file", "sqlite"])
async def test_session_owns_calls_and_reads_opaque_evidence_after_task_close(workspace, backend):
    if backend == "sqlite":
        with (workspace / "agentqit.yaml").open("a") as manifest:
            manifest.write("\nsessions:\n  evidenceBackend: sqlite\n")
    port = Port()
    async with AgentQit(workspace, env=_ENV, http_factory=lambda: port) as client:
        async with client.session() as session:
            rejected = await session.invoke("items.create", allow_mutation=True)
            assert rejected.exit_code == ExitCode.BLOCKED and rejected.error.code == "HOST_MUTATION_BLOCKED"
            assert rejected.error.execution_outcome == "not_sent" and not port.calls and not port.closes
            result = await session.observe("items.get", _INPUT)
            assert result.status == ResultStatus.SUCCESS and "synthetic-private" not in result.model_dump_json()
            assert port.calls[0][1].session_id == session.id and port.closes == 1
            summary = (await session.evidence(limit=1)).result
            assert summary["total"] == 1 and "input" not in summary["attempts"][0]
        assert session.close_result.status == ResultStatus.SUCCESS
        assert "journal" not in session.close_result.result
        assert (await session.evidence(limit=101)).error.code == "EVIDENCE_INPUT_INVALID"
        detail = await session.evidence(detail=True)
        (attempt,) = detail.result["attempts"]
        assert attempt["requested_input"] == attempt["input"] == _INPUT
        assert result.evidence == [attempt["attempt_id"]]
        assert CommandResult.model_validate(attempt["result"]) == result
        assert "synthetic-private" not in detail.model_dump_json() and str(workspace) not in detail.model_dump_json()
        with pytest.raises(RuntimeError):
            await session.observe("items.get", _INPUT)
        async with client.session() as other:
            assert other.id != session.id and (await other.evidence()).result["total"] == 0
    await client.aclose()
    await session.aclose()
    assert port.closes == 1
    with pytest.raises(RuntimeError):
        await session.evidence()


async def test_observation_and_false_like_strings_cannot_approve_a_write(workspace):
    port = Port()
    async with (
        AgentQit(workspace, mutations_allowed=True, env=_ENV, http_factory=lambda: port) as client,
        client.session() as session,
    ):
        blocked = await session.observe("items.create")
        assert blocked.error.code == "READ_ONLY_TOOL" and blocked.error.execution_outcome == "not_sent"
        rejected = await session.invoke("items.create", allow_mutation="false")
        assert rejected.error.code == "MUTATION_BLOCKED"
        assert port.closes == 1 and not port.calls


async def test_cancellation_during_dispatch_keeps_pending_attempt_and_closes_once(workspace):
    entered = asyncio.Event()

    class Waiting(Port):
        async def send(self, request, context):
            entered.set()
            await asyncio.Future()

    port = Waiting()
    async with AgentQit(workspace, env=_ENV, http_factory=lambda: port) as client:
        async with client.session() as session:
            task = asyncio.create_task(session.invoke("items.get", _INPUT))
            await asyncio.wait_for(entered.wait(), timeout=3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        (record,) = (await session.evidence(detail=True)).result["attempts"]
        assert record["result"] is None
    assert port.closes == 1


@pytest.mark.parametrize("failed_build", [False, True])
async def test_direct_cancellation_during_port_cleanup_is_drained(workspace, failed_build):
    if failed_build:
        catalog = workspace / "operations/items.yaml"
        catalog.write_text(catalog.read_text().replace("service: api", "service: unknown"))
    began, release = asyncio.Event(), asyncio.Event()

    class SlowClose(Port):
        async def aclose(self):
            began.set()
            await release.wait()
            await super().aclose()

    port = SlowClose()
    async with AgentQit(workspace, env={}, http_factory=lambda: port) as client:
        task = asyncio.create_task(client.plan("items.get", _INPUT))
        await asyncio.wait_for(began.wait(), timeout=3)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert port.closes == 1 and not port.calls


async def test_failed_setup_exposes_normalized_errors(workspace):
    with pytest.raises(RuntimeFailure) as missing:
        async with AgentQit(workspace / "missing", env={}):
            pytest.fail("invalid manifest was accepted")
    assert missing.value.code == "WORKSPACE_INVALID"
    async with AgentQit(workspace, env={}) as client:
        with pytest.raises(RuntimeFailure) as unconfigured:
            async with client.session(browser=True):
                pytest.fail("browser started without configuration")
        assert unconfigured.value.code == "BROWSER_NOT_CONFIGURED"
        async with client.session() as session:
            assert (await session.evidence()).result["total"] == 0


@pytest.mark.parametrize("exit_kind", ["body_error", "cancel", "close_cancel", "startup_error", "cleanup_error"])
async def test_optional_browser_close_on_every_exit(workspace, monkeypatch, exit_kind):
    with (workspace / "agentqit.yaml").open("a") as stream:
        stream.write("\nbrowser:\n  allowedOrigins: [https://web.example.invalid]\n")
    entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    events, sessions = [], []

    class Browser:
        def __init__(self, *args):
            events.append("built")

        async def start(self):
            if exit_kind == "startup_error":
                raise RuntimeError("synthetic-private")
            events.append("started")

        async def aclose(self):
            closing.set()
            if exit_kind == "close_cancel":
                await release.wait()
            events.append("closed")
            if exit_kind == "cleanup_error":
                raise RuntimeError("synthetic-private")

    monkeypatch.setattr("qa_runtime.adapters.playwright.PlaywrightBrowserAdapter", Browser)

    async def run():
        async with AgentQit(workspace, env={}) as client:
            assert (await client.plan("browser.observe")).exit_code == 0
            assert not events
            async with client.session(browser=True) as session:
                sessions.append(session)
                entered.set()
                if exit_kind == "body_error":
                    raise ValueError("consumer failure")
                if exit_kind == "cancel":
                    await anyio.sleep_forever()
            return session.close_result

    if exit_kind == "body_error":
        with pytest.raises(ValueError, match="consumer failure"):
            await run()
    elif exit_kind == "startup_error":
        with pytest.raises(RuntimeFailure) as failure:
            await run()
        assert "synthetic-private" not in str(failure.value)
    elif exit_kind == "cleanup_error":
        result = await run()
        assert result.status == ResultStatus.PARTIAL and result.warnings
        assert "synthetic-private" not in result.model_dump_json()
    else:
        task = asyncio.create_task(run())
        moment = closing if exit_kind == "close_cancel" else entered
        await asyncio.wait_for(moment.wait(), timeout=3)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert sessions[0].close_result.status == ResultStatus.SUCCESS
    assert events == (["built", "closed"] if exit_kind == "startup_error" else ["built", "started", "closed"])
