"""Generate one operation in memory and invoke it through the public runtime."""

import hashlib
import json
from pathlib import Path

import pytest

from qa_autonomous.feature.catalog import ReadPermit, discover, generate
from qa_autonomous.feature.design import TableDesigner, design
from qa_autonomous.sdk.design import Binding, Feature
from qa_autonomous.sdk.messages import digest
from qa_runtime.api import AgentQit
from qa_runtime.errors import RuntimeFailure
from qa_runtime.models import HttpResult

BRIEF = Path(__file__).parents[2] / "examples/autonomous/pass-check.json"


def contract():
    return {
        "openapi": "3.1.0",
        "info": {"title": "Visits", "version": "1"},
        "paths": {
            "/available": {
                "get": {
                    "operationId": "garden.available",
                    "parameters": [{"name": "visitor", "in": "query", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "availability"}},
                }
            }
        },
    }


def pin(document):
    raw = json.dumps(document).encode()
    permit = ReadPermit(
        capability="availability",
        operation="garden.available",
        service="garden",
        path="/available",
        parameters=("visitor",),
        source_sha256=hashlib.sha256(raw).hexdigest(),
    )
    return permit, raw


@pytest.mark.anyio
async def test_live_catalog_materialization(tmp_path):
    feature = Feature.model_validate_json(BRIEF.read_bytes())
    plan = await design(feature, TableDesigner())
    permit, raw = pin(contract())
    contracts = {permit.source_sha256: raw}
    gaps = discover(plan, (), (), (), contracts)
    assert gaps.gaps[0].reason == "unknown_capability"
    ready = discover(plan, (), (), (permit,), contracts)
    assert not ready.gaps
    (op,) = ready.generated
    assert ready.resolve("availability").definition_sha256 == digest(op)
    assert not op.mutating and op.admission == "prototype"
    assert discover(plan, (op,), (), (permit,), contracts).gaps[0].reason == "catalog_collision"
    binding = Binding(capability="availability", operation=op.id, definition_sha256=digest(op))
    assert discover(plan, (op,), (binding,), (), contracts).generated == ()
    assert discover(plan, (), (binding,), (), contracts).gaps[0].reason == "stale_binding"
    assert discover(plan, (), (), (permit,), {}).gaps[0].reason == "needs_authoring"
    with pytest.raises(RuntimeFailure):
        discover(plan, (op,), (binding,), (permit,), contracts)

    (tmp_path / "agentqit.yaml").write_text(
        json.dumps({"apiVersion": "agentqit/v1", "name": "garden", "registry": ["ops.yaml"]})
    )
    (tmp_path / "profile.yaml").write_text(
        json.dumps(
            {
                "environment": "qa",
                "services": {"garden": {"baseUrl": "https://garden.invalid", "retryUnauthorized": False}},
            }
        )
    )
    (tmp_path / "ops.yaml").write_text(
        json.dumps(
            {
                "apiVersion": "qa.runtime/v1",
                "kind": "OperationRegistry",
                "operations": [op.model_dump(mode="json", by_alias=True, exclude_unset=True)],
            }
        )
    )
    seen = []

    class Port:
        async def send(self, request, context):
            seen.append((request.method, request.url, request.query))
            return HttpResult(status_code=200, body={"available": True})

        async def aclose(self):
            pass

    async with AgentQit(tmp_path, http_factory=Port) as api:
        assert digest(await api.describe(op.id)) == binding.definition_sha256
        assert (await api.plan(op.id, {"visitor": "one"})).status == "success"
        assert not seen
        async with api.session() as session:
            result = await session.observe(op.id, {"visitor": "one"})
            assert result.result["body"]["available"] is True
            assert len((await session.evidence(detail=True)).result["attempts"]) == 1
    assert seen == [("GET", "https://garden.invalid/available", {"visitor": "one"})]


@pytest.mark.parametrize("attack", ["method", "server", "callback", "header", "ref", "collision", "traversal", "hash"])
def test_reject_unsafe_draft(attack):
    doc = contract()
    item = doc["paths"]["/available"]
    if attack == "method":
        item["post"] = item.pop("get")
    if attack == "server":
        doc["servers"] = [{"url": "https://other.invalid"}]
    if attack == "callback":
        item["get"]["callbacks"] = {}
    if attack == "header":
        item["get"]["parameters"][0]["in"] = "header"
    if attack == "ref":
        item["get"]["parameters"] = [{"$ref": "file:///not-allowed"}]
    if attack == "collision":
        doc["paths"]["/other"] = item
    permit, raw = pin(doc)
    if attack == "traversal":
        permit = permit.model_copy(update={"path": "/../available"})
    if attack == "hash":
        raw += b" "
    with pytest.raises(RuntimeFailure):
        generate(permit, raw)
