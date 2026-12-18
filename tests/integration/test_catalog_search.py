"""Public discovery parity and the reviewed offline retrieval experiment."""

from __future__ import annotations

import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import Client
from typer.testing import CliRunner

from qa_cli.app import app
from qa_mcp.server import create_server
from qa_runtime.api import AgentQit, CommandResult, RuntimeFailure
from qa_runtime.models import HttpResult
from qa_runtime.registry import OperationRegistry

ROOT = Path(__file__).resolve().parents[2]


def http(identifier, purpose, *, service="api", admission="agent-read", write=False):
    return {
        "id": identifier,
        "purpose": purpose,
        "mutating": write,
        "admission": admission,
        "config": {"service": service, "method": "POST" if write else "GET", "path": "/test"},
    }


@pytest.fixture
def workspace(tmp_path):
    operations = [
        http("orders.get", "Get order details", admission="expert-only")
        | {"parameters": {"id": {"type": "integer", "location": "query", "required": True}}},
        http("orders.cancel", "Cancel an order", admission="agent-mutate", write=True),
        http("orders.list", "List orders"),
        http("audit.orders.cancel", "Read historical audit", service="API", admission="diagnostic"),
        http("ties.b", "Same purpose"),
        http("ties.a", "Same purpose"),
        {
            "id": "orders.history",
            "kind": "db-query",
            "purpose": "Read older orders",
            "config": {"database": "audit", "statement": "SELECT 1"},
        },
    ]
    (tmp_path / "agentqit.yaml").write_text(
        json.dumps({"apiVersion": "agentqit/v1", "name": "example", "registry": ["operations.yaml"]})
    )
    (tmp_path / "profile.yaml").write_text(
        json.dumps(
            {
                "environment": "qa",
                "services": {"api": {"baseUrl": "https://api.invalid"}, "API": {"baseUrl": "https://audit.invalid"}},
            }
        )
    )
    (tmp_path / "operations.yaml").write_text(
        json.dumps({"apiVersion": "qa.runtime/v1", "kind": "OperationRegistry", "operations": operations})
    )
    return tmp_path


def cli(workspace, product, **filters):
    if product:
        args = ["registry", "list", "--registry", str(workspace / "operations.yaml")]
    else:
        args = ["workspace", "list", "--workspace", str(workspace)]
    for key, value in filters.items():
        if key == "mutating":
            args.append("--mutating" if value else "--read-only")
        elif key in {"kinds", "services", "admissions"}:
            for name in value:
                args.extend(["--" + key[:-1], name])
        else:
            args.extend(["--search" if key == "query" and product else "--" + key, str(value)])
    response = CliRunner().invoke(app, [*args, "--output", "json"])
    assert not response.stderr
    result = CommandResult.model_validate_json(response.stdout)
    assert result.exit_code == response.exit_code
    return result


@pytest.mark.anyio
async def test_equivalent_discovery_across_both_clis_python_and_mcp(workspace):
    cases = [
        ({"query": "  OrDeRs.gEt "}, ["orders.get"]),
        ({"query": "orders\uff0eget"}, ["orders.get"]),
        ({"query": "ders.g"}, ["orders.get"]),
        ({"query": "orders.cancel"}, ["orders.cancel", "audit.orders.cancel"]),
        ({"query": "orders.cancel", "mode": "substring"}, ["audit.orders.cancel", "orders.cancel"]),
        ({"query": "  ОТМЕНИТЬ    заказ ", "mutating": True}, ["orders.cancel"]),
        ({"query": "void order", "mode": "substring"}, []),
        ({"query": "listar pedidos"}, ["orders.list"]),
        ({"query": "same purpose"}, ["ties.a", "ties.b"]),
        ({"query": "same purpose", "limit": 1, "offset": 1}, ["ties.b"]),
        ({"query": "same purpose", "offset": 2}, []),
        ({"query": "no matching content"}, []),
        (
            {"query": "orders", "kinds": ["  HTTP "], "services": [" api "], "mutating": False},
            ["orders.get", "orders.list"],
        ),
        (
            {"query": "orders", "kinds": ["db-query", "http"], "admissions": ["PROTOTYPE", " Agent-Read "]},
            ["orders.history", "orders.list"],
        ),
        ({"query": "orders", "services": ["API"]}, ["audit.orders.cancel"]),
        (
            {"query": "orders", "services": ["api", "API"], "admissions": ["expert-only", "diagnostic"]},
            ["orders.get", "audit.orders.cancel"],
        ),
        ({"query": "orders", "services": ["api"], "kinds": ["db-query"]}, []),
        ({"query": "  ", "limit": 2, "offset": 1}, ["orders.cancel", "orders.get"]),
    ]
    async with AgentQit(workspace, env={}) as api, Client(create_server(workspace)) as client:
        for filters, expected in cases:
            page = (await api.search(**filters)).model_dump(mode="json")
            assert [row["id"] for row in page["operations"]] == expected, filters
            assert page == cli(workspace, False, **filters).result
            mcp = await client.call_tool("search_operations", filters)
            assert not mcp.is_error and mcp.structured_content["result"] == page, filters
            product = cli(workspace, True, **filters).result
            for item in product["operations"]:
                assert item.pop("requiredParameters") == (["id"] if item["id"] == "orders.get" else [])
                assert item.pop("optionalParameters") == []
            assert product == page, filters
    assert not (workspace / ".agentqit").exists()


@pytest.mark.anyio
async def test_invalid_filters_fail_consistently_without_echoing_input(workspace):
    cases = [
        ({"kinds": ["http", "private-canary"]}, "INVALID_KIND_FILTER"),
        ({"services": ["private-canary"]}, "INVALID_SERVICE_FILTER"),
        ({"admissions": ["private-canary"]}, "INVALID_ADMISSION_FILTER"),
        ({"admissions": ["  "]}, "INVALID_ADMISSION_FILTER"),
        ({"mode": "private-canary"}, "INVALID_SEARCH_MODE"),
    ]
    async with AgentQit(workspace, env={}) as api, Client(create_server(workspace)) as client:
        for arguments, expected in cases:
            with pytest.raises(RuntimeFailure) as caught:
                await api.search(**arguments)
            assert caught.value.code == expected
            response = await client.call_tool("search_operations", arguments)
            assert response.is_error
            for result in (
                CommandResult.model_validate(response.structured_content),
                cli(workspace, True, **arguments),
                cli(workspace, False, **arguments),
            ):
                assert result.exit_code == 2 and result.error.code == expected
                assert "private-canary" not in result.model_dump_json()
        for invalid in ({"limit": True}, {"offset": False}, {"mutating": "false"}):
            with pytest.raises(RuntimeFailure):
                await api.search(**invalid)
            assert (await client.call_tool("search_operations", invalid)).is_error
        for invalid in ({"query": "x" * 257}, {"limit": 101}, {"offset": -1}, {"limit": 0}):
            with pytest.raises(RuntimeFailure):
                await api.search(**invalid)
            for product in (True, False):
                assert cli(workspace, product, **invalid).exit_code == 2


def test_legacy_product_listing_preserves_full_filtered_results(workspace):
    catalog = workspace / "operations.yaml"
    data = json.loads(catalog.read_text())
    data["operations"] = [http(f"read.{i:03}", "Read items") for i in range(110)]
    catalog.write_text(json.dumps(data))
    registry = OperationRegistry.load(catalog)
    for filters in ({}, {"kinds": ["http"], "services": ["api"], "mutating": False}):
        full = cli(workspace, True, **filters)
        assert full.result == {"operations": registry.summaries(**filters)}
        assert len(full.result["operations"]) == 110
    for args in ({"query": ""}, {"mode": "ranked"}, {"offset": 0}):
        page = cli(workspace, True, **args).result
        assert page["total"] == 110 and page["limit"] == len(page["operations"]) == 20
    page = cli(workspace, True, limit=100, offset=100).result
    assert page["total"] == 110 and len(page["operations"]) == 10
    assert page["operations"][-1]["id"] == "read.109"


@pytest.mark.anyio
async def test_ranked_selection_neither_grants_nor_denies_execution(workspace):
    calls = []

    class Port:
        async def send(self, request, context):
            calls.append(request.method)
            return HttpResult(status_code=200, body={})

        async def aclose(self):
            pass

    async with AgentQit(workspace, env={}, http_factory=Port) as client, client.session() as session:
        [write] = (await client.search("отменить заказ", admissions=["agent-mutate"])).operations
        denied = await session.invoke(write.id, allow_mutation=True)
        assert denied.error.code == "HOST_MUTATION_BLOCKED" and not calls
        [read] = (await client.search("fetch order", admissions=["expert-only"])).operations
        assert (await session.observe(read.id, {"id": 3})).exit_code == 0
        assert calls == ["GET"]
    async with Client(create_server(workspace)) as client:
        found = await client.call_tool("search_operations", {"query": "void order", "mutating": True})
        [write] = found.structured_content["result"]["operations"]
        denied = await client.call_tool("invoke_operation", {"operation_id": write["id"], "allow_mutation": True})
        assert denied.is_error and denied.structured_content["error"]["code"] == "HOST_MUTATION_BLOCKED"


def test_reviewed_retrieval_report_matches_the_original_substring_algorithm(tmp_path):
    script = ROOT / "tools/benchmark_search.py"
    output = tmp_path / "report.json"
    subprocess.run([sys.executable, str(script), "--output", str(output)], cwd=tmp_path, timeout=60, check=True)
    report = json.loads(output.read_text())
    benchmark = runpy.run_path(str(script))
    registry, labels = benchmark["catalog"]()
    assert report == benchmark["benchmark"]()
    assert report["catalog_operations"] == 514 and report["distractors"] == 500 and report["queries"] == 24
    fixture = json.loads(benchmark["FIXTURE"].read_text())
    targets = {item[0] for item in fixture["operations"]}
    assert targets == {identifier for label in labels for identifier in label["relevant"]}
    assert len({label["query"] for label in labels}) == len(labels)
    assert all(label["intent"].strip() for label in labels)
    baseline = report["substring"]
    for case in baseline["cases"]:
        term = case["query"].strip().casefold()
        assert (
            case["ids"]
            == [
                item.id
                for item in registry.operations()
                if term in item.id.casefold() or term in item.purpose.casefold()
            ][:5]
        )
    ranked = report["ranked"]
    assert baseline["positive_queries"] == ranked["positive_queries"] == 23
    assert baseline["macro_recall_at_5"] == round(5 / 23, 6)
    assert ranked["macro_recall_at_5"] == round(20 / 23, 6)
    assert (baseline["wrong_first"], ranked["wrong_first"]) == (4, 0)
    assert (baseline["unanswered_positive"], ranked["unanswered_positive"]) == (14, 3)
    assert (baseline["irrelevant_at_5"], ranked["irrelevant_at_5"]) == (20, 37)
    assert (baseline["page_bytes"], ranked["page_bytes"]) == (4906, 9455)
