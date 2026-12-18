"""Run the same synthetic plugin through both CLIs, an in-memory MCP client and the Python API."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from mcp import Client
from typer.testing import CliRunner

from qa_cli.app import app
from qa_mcp.server import create_server
from qa_runtime.api import AgentQit
from qa_runtime.application import WorkspaceApplication
from qa_runtime.contracts import CommandResult, ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import RunStore
from qa_runtime.ports.product import ProductComponents, ProductPlugin
from qa_runtime.workspace import Workspace


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    events = []

    class Handler:
        kind = "fixture"

        def compile(self, operation, profile):
            return operation.id

        def validate_input(self, plan, params):
            events.append("validate")

        async def execute(self, plan, params, context):
            events.append("execute")
            if plan == "timeout":
                raise RuntimeFailure(ExitCode.ENVIRONMENT_UNAVAILABLE, "FIXTURE_TIMEOUT", "Read state before retrying")
            return {"quantity": params["quantity"], "password": "fixture-only"}

        async def capture(self, plan, context):
            events.append("capture")
            return {"cursor": {"offset": 17}}

        async def aclose(self):
            events.append("close")

    catalog = tmp_path / "operations.yaml"
    catalog.write_text(
        json.dumps(
            {
                "apiVersion": "qa.runtime/v1",
                "kind": "OperationRegistry",
                "operations": [
                    {
                        "id": name,
                        "purpose": f"Synthetic {name}",
                        "kind": "fixture",
                        "mutating": name != "read",
                        "parameters": {"quantity": {"type": "integer", "default": 3}},
                    }
                    for name in ("read", "write", "timeout")
                ],
            }
        )
    )
    (tmp_path / "agentqit.yaml").write_text(
        json.dumps(
            {
                "apiVersion": "agentqit/v1",
                "name": "sample",
                "product": "sample",
                "profile": "qa.yaml",
            }
        )
    )
    (tmp_path / "qa.yaml").write_text('{"environment": "qa"}')
    plugin = ProductPlugin("sample", catalog, runtime_factory=lambda *_: ProductComponents(handlers=[Handler()]))
    monkeypatch.setattr("qa_runtime.plugins.product_plugin_for", lambda _: plugin)
    monkeypatch.setattr("qa_runtime.workspace.product_plugin_for", lambda _: plugin)
    monkeypatch.setenv("QA_CLI_PRODUCT", "sample")
    monkeypatch.setenv("QA_CLI_PROFILES_DIR", str(tmp_path))
    monkeypatch.setenv("QA_CLI_PROFILE", "qa")
    return events, Handler


def cli(*args):
    response = CliRunner().invoke(app, [*args, "--output", "json"])
    assert response.stderr == ""
    result = CommandResult.model_validate_json(response.stdout)
    assert result.exit_code == response.exit_code
    return result


async def tool(server, name, **args):
    async with Client(server) as client:
        if name in {"observe_operation", "invoke_operation", "checkpoint_operation"}:
            opened = await client.call_tool("open_session", {})
            args["session_id"] = opened.structured_content["result"]["session_id"]
        response = await client.call_tool(name, args)
        result = CommandResult.model_validate(response.structured_content)
        assert response.is_error == bool(result.exit_code)
        return result


def test_discovery_shares_matching_and_contracts(fixture, tmp_path):
    query = " SyNtHeTiC ReAd "
    product = cli("registry", "list", "--search", query).result["operations"]
    workspace = cli("workspace", "list", "--workspace", str(tmp_path), "--query", query).result
    server = create_server(tmp_path)
    assert asyncio.run(tool(server, "search_operations", query=query)).result == workspace
    assert workspace["total"] == len(product) == 1
    assert workspace["operations"][0].items() <= product[0].items()
    product = cli("registry", "describe", "read").result
    workspace = cli("workspace", "describe", "read", "--workspace", str(tmp_path)).result
    assert asyncio.run(tool(server, "describe_operation", operation_id="read")).result == workspace
    assert {key: product[key] for key in workspace} == workspace
    assert fixture[0] == []


def test_product_description_preserves_sensitive_parameter_schema(fixture, tmp_path):
    catalog = tmp_path / "operations.yaml"
    document = json.loads(catalog.read_text())
    document["operations"][0]["parameters"] = {
        "token": {"type": "string", "required": True, "location": "credential-body"},
        "password": {"type": "string", "default": "private-default"},
        "credentials": {
            "type": "array",
            "items": {"type": "object", "properties": {"value": {"type": "string", "default": "private-nested"}}},
        },
    }
    catalog.write_text(json.dumps(document))
    result = cli("registry", "describe", "read")
    parameters = result.result["parameters"]
    assert parameters["token"]["required"] and parameters["token"]["type"] == "string"
    assert parameters["token"]["location"] == "credential-body"
    assert parameters["password"]["default"] == "***"
    assert parameters["credentials"]["items"]["properties"]["value"]["default"] == "***"
    assert "private-" not in result.model_dump_json()


def test_workspace_cli_shutdown_failure_preserves_write(fixture, tmp_path, monkeypatch):
    async def fail_shutdown(self):
        raise RuntimeError("fixture-only")

    monkeypatch.setattr(WorkspaceApplication, "aclose", fail_shutdown)
    result = cli("workspace", "invoke", "write", "--workspace", str(tmp_path), "--allow-mutation")
    assert result.exit_code == 0 and result.result == {"quantity": 3, "password": "***"}
    assert "cleanup failed" in result.warnings[0] and "fixture-only" not in result.model_dump_json()
    assert fixture[0] == ["validate", "execute", "close"]


def test_failed_pending_write_prevents_dispatch(fixture, tmp_path, monkeypatch):
    def fail_begin(*args, **kwargs):
        raise RuntimeFailure(ExitCode.ENVIRONMENT_UNAVAILABLE, "EVIDENCE_UNAVAILABLE", "Cannot write pending attempt")

    monkeypatch.setattr(RunStore, "begin", fail_begin)
    product = cli("invoke", "write", "--allow-mutation", "--run-dir", str(tmp_path / "run"))
    mcp = asyncio.run(
        tool(
            create_server(tmp_path, mutations_allowed=True),
            "invoke_operation",
            operation_id="write",
            allow_mutation=True,
        )
    )
    assert product.exit_code == mcp.exit_code == 4 and product.error == mcp.error
    assert product.error.execution_outcome == "not_sent"
    assert fixture[0] == ["validate", "close"] * 2


@pytest.mark.parametrize(
    "case",
    [
        "plan",
        "read",
        "write",
        "rejected",
        "checkpoint",
        "timeout",
        "evidence",
        "cleanup",
        "both",
    ],
)
def test_operation_parity(case, fixture, tmp_path, monkeypatch):
    events, handler = fixture
    finish = RunStore.finish
    fail_evidence = case in {"evidence", "both"}
    fail_cleanup = case in {"cleanup", "both"}

    def finish_record(store, attempt, result):
        events.append("finish")
        if fail_evidence:
            raise OSError("fixture-only")
        return finish(store, attempt, result)

    async def broken_close(self):
        events.append("close")
        raise RuntimeError("fixture-only")

    monkeypatch.setattr(RunStore, "finish", finish_record)
    if fail_cleanup:
        monkeypatch.setattr(handler, "aclose", broken_close)
    if case == "rejected":
        (tmp_path / "qa.yaml").write_text('{"environment": "staging"}')
    mode = case if case in {"plan", "checkpoint"} else "invoke"
    operation = "read" if case in {"read", "checkpoint"} else "timeout" if case == "timeout" else "write"
    authorized = mode == "invoke" and operation != "read"
    flags = ["--allow-mutation"] if authorized else []
    run = tmp_path / "run"
    product = cli(mode, operation, *flags, *([] if case == "plan" else ["--run-dir", str(run)]))
    product_events = events.copy()
    events.clear()

    if case == "checkpoint":

        async def capture():
            application = WorkspaceApplication(Workspace.load(tmp_path))
            try:
                return await application.capture(operation)
            finally:
                await application.aclose()

        workspace = asyncio.run(capture())
    else:
        workspace = cli("workspace", mode, operation, "--workspace", str(tmp_path), *flags)
    workspace_events = events.copy()
    events.clear()

    server = create_server(tmp_path, mutations_allowed=True)
    name = {"plan": "plan_operation", "read": "observe_operation", "checkpoint": "checkpoint_operation"}.get(
        case, "invoke_operation"
    )
    mcp = asyncio.run(tool(server, name, operation_id=operation, **({"allow_mutation": True} if authorized else {})))
    mcp_events = events.copy()
    events.clear()

    async def embedded():
        async with AgentQit(tmp_path, mutations_allowed=True, env={}) as client:
            if mode == "plan":
                return await client.plan(operation)
            async with client.session() as session:
                if mode == "checkpoint":
                    return await session.checkpoint(operation)
                if case == "read":
                    return await session.observe(operation)
                return await session.invoke(operation, allow_mutation=authorized)

    python = asyncio.run(embedded())
    assert events == mcp_events
    assert python.command == mcp.command
    assert python.exit_code == mcp.exit_code and python.status == mcp.status
    assert python.error == mcp.error and python.warnings == mcp.warnings
    assert python.result == mcp.result and bool(python.evidence) == bool(mcp.evidence)
    assert "fixture-only" not in python.model_dump_json()
    assert product.command == workspace.command == mcp.command == f"{mode} {operation}"
    assert product.exit_code == workspace.exit_code == mcp.exit_code == {"timeout": 4, "rejected": 7}.get(case, 0)
    assert product.status == workspace.status == mcp.status
    assert product.error == workspace.error == mcp.error
    if case == "plan":
        assert product_events == workspace_events == events == ["validate", "close"]
        assert workspace.result == mcp.result == {key: product.result[key] for key in workspace.result}
        assert workspace.result["input"] == {"quantity": 3} and workspace.result["network_checked"] is False
        return

    assert product.result == workspace.result == mcp.result
    if case == "rejected":
        assert product.error.execution_outcome == "not_sent"
        assert product_events == workspace_events == ["close"]
        assert events == ["finish", "close"]  # Sessions count rejected attempts, standalone journals skip them.
        assert RunStore(run).records() == ()
        return
    if case == "timeout":
        assert product.error.execution_outcome == "unknown" and product.error.retry_advice == "read_state_first"
    elif case == "checkpoint":
        assert product.result == {"cursor": {"offset": 17}}
    else:
        assert product.result == {"quantity": 3, "password": "***"}
    dispatch = ["capture"] if case == "checkpoint" else ["validate", "execute"]
    assert product_events == events == [*dispatch, "finish", "close"]
    assert workspace_events == [*dispatch, "close"]  # One-shot workspace CLI has no journal.
    assert product.warnings == mcp.warnings and len(product.warnings) == fail_evidence + fail_cleanup
    assert len(workspace.warnings) == int(fail_cleanup)
    for response in (product, mcp):
        assert "fixture-only" not in response.model_dump_json()
        assert bool(response.evidence) is not fail_evidence
        if not fail_evidence:
            (saved,) = RunStore(Path(response.evidence[0]).parent).records()
            assert saved.result.run_id == response.run_id
            assert saved.result.result == response.result and saved.result.error == response.error
        else:
            assert "before retrying" in response.warnings[0]
    if fail_evidence:
        assert RunStore(run).records()[0].result is None
