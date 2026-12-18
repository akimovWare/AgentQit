from __future__ import annotations

import json
import shutil
from pathlib import Path

import httpx
import pytest
import yaml
from mcp import Client
from typer.testing import CliRunner

from qa_cli.app import app
from qa_mcp.server import create_server
from qa_runtime.adapters.httpx import HttpxAdapter
from qa_runtime.application import WorkspaceApplication
from qa_runtime.workspace import Workspace

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "decimal-input"


def test_workspace_decimal_example_plans_offline():
    result = CliRunner().invoke(
        app,
        [
            "workspace",
            "plan",
            "quotes.create",
            "--workspace",
            str(EXAMPLE),
            "--input-file",
            str(EXAMPLE / "input.json"),
        ],
    )
    planned = json.loads(result.stdout)["result"]
    assert result.exit_code == 0 and not planned["network_checked"]
    assert planned["input"] == json.loads((EXAMPLE / "input.json").read_text())


@pytest.mark.anyio
async def test_mcp_exact_decimal_wire_types_and_legacy_response_decoding(tmp_path):
    directory = shutil.copytree(EXAMPLE, tmp_path / "workspace")
    calls = []

    def handle(request):
        calls.append(request.content)
        return httpx.Response(200, content=b'{"ordinary":1.25}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as transport:
        server = create_server(
            directory,
            mutations_allowed=True,
            application_factory=lambda ws, allowed: WorkspaceApplication(
                ws, mutations_allowed=allowed, http_factory=lambda: HttpxAdapter(transport)
            ),
        )
        async with Client(server) as client:
            inputs = json.loads((directory / "input.json").read_text())
            args = {"operation_id": "quotes.create", "inputs": inputs}
            plan = await client.call_tool("plan_operation", args)
            assert plan.structured_content["result"]["input"] == inputs and calls == []
            opened = await client.call_tool("open_session", {})
            sid = opened.structured_content["result"]["session_id"]
            args.update(session_id=sid, allow_mutation=True)
            response = await client.call_tool("invoke_operation", args)
            assert response.structured_content["result"]["body"] == {"ordinary": 1.25}
            assert calls == [b'{"amount":123456789.123456789,"rate":"0.000000000000000010"}']
            evidence = await client.call_tool("read_evidence", {"session_id": sid, "detail": True})
            (record,) = evidence.structured_content["result"]["attempts"]
            assert record["requested_input"] == record["input"] == inputs
            rejected = await client.call_tool(
                "invoke_operation", args | {"inputs": inputs | {"amount": float(inputs["amount"])}}
            )
            assert rejected.is_error and rejected.structured_content["error"]["execution_outcome"] == "not_sent"
            assert len(calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["-12.3400", "0.000000001", "-0.00", "17"])
async def test_exact_decimal_root_keeps_fixed_point_digits(tmp_path, value):
    directory = shutil.copytree(EXAMPLE, tmp_path / "workspace")
    path = directory / "operations.yaml"
    catalog = yaml.safe_load(path.read_text())
    operation = catalog["operations"][0]
    del operation["parameters"]["rate"]
    operation["parameters"]["amount"]["name"] = "total"
    operation["config"]["bodyRootParameter"] = "amount"
    path.write_text(yaml.safe_dump(catalog))
    bodies = []

    def handle(request):
        bodies.append(request.content)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as transport:
        application = WorkspaceApplication(
            Workspace.load(directory), mutations_allowed=True, http_factory=lambda: HttpxAdapter(transport)
        )
        try:
            result = await application.invoke("quotes.create", {"amount": value}, allow_mutation=True)
            assert result.exit_code == 0 and bodies == [value.encode()]
        finally:
            await application.aclose()
