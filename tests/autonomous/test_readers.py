"""Use the actual public clients and an owned in-memory transport."""

import json
from contextlib import AsyncExitStack

import pytest
from mcp import Client

from qa_autonomous.adapters.agentqit import Binding, MCPReader, PythonReader
from qa_autonomous.sdk.messages import Action, digest
from qa_mcp.server import create_server
from qa_runtime.api import AgentQit
from qa_runtime.application import WorkspaceApplication
from qa_runtime.errors import RuntimeFailure
from qa_runtime.models import HttpResult


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["python", "mcp"])
async def test_exact_session_evidence(tmp_path, kind):
    (tmp_path / "agentqit.yaml").write_text(
        json.dumps({"apiVersion": "agentqit/v1", "name": "observatory", "registry": ["operations.yaml"]})
    )
    (tmp_path / "profile.yaml").write_text(
        json.dumps(
            {"environment": "qa", "services": {"dome": {"baseUrl": "https://dome.invalid", "retryUnauthorized": False}}}
        )
    )
    (tmp_path / "operations.yaml").write_text(
        json.dumps(
            {
                "apiVersion": "qa.runtime/v1",
                "kind": "OperationRegistry",
                "operations": [
                    {
                        "id": "dome.preview",
                        "purpose": "Inspect a slot",
                        "config": {"service": "dome", "method": "GET", "path": "/preview"},
                        "parameters": {"slot": {"type": "string", "required": True, "location": "query"}},
                    }
                ],
            }
        )
    )
    calls = []

    class Port:
        async def send(self, request, context):
            calls.append(request)
            return HttpResult(status_code=200, body={"available": True})

        async def aclose(self):
            pass

    async with AsyncExitStack() as stack:
        if kind == "python":
            client = await stack.enter_async_context(AgentQit(tmp_path, http_factory=Port))
            reader = PythonReader
        else:
            server = create_server(
                tmp_path, application_factory=lambda ws, allowed: WorkspaceApplication(ws, http_factory=Port)
            )
            client = await stack.enter_async_context(Client(server))
            reader = MCPReader

        def resolve(action):
            return {"slot": "maple"}

        action = Action(
            kind="propose_action",
            operation="dome.preview",
            input_refs=("slot-A",),
            expected_ref="rule",
            check_id="first",
        )
        meta = await reader(client, (), resolve).describe(action.operation)
        binding = Binding(action, digest(meta), digest(resolve(action)))
        host = reader(client, (binding,), resolve)
        with pytest.raises(RuntimeFailure):
            await host.observe(action)
        assert not (await host.plan(action))["network_checked"] and calls == []
        evidence = await host.observe(action)
        assert evidence["body"] == {"available": True}
        assert evidence["session_id"].startswith("session_")
        assert evidence["evidence_attempt_id"].startswith("attempt_")
        with pytest.raises(RuntimeFailure):
            await host.observe(action)
        with pytest.raises(RuntimeFailure):
            await host.plan(action.model_copy(update={"operation": "other"}))
        assert len(calls) == 1 and calls[0].method == "GET"
        await host.aclose()
