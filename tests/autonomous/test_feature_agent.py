from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from qa_autonomous.feature.agent import FeatureAgent
from qa_autonomous.feature.catalog import Inventory
from qa_autonomous.feature.design import TableDesigner
from qa_autonomous.sdk.design import Binding, Feature, Gap
from qa_autonomous.sdk.messages import digest
from qa_runtime.errors import RuntimeFailure

EXAMPLE = Path(__file__).parents[2] / "examples/autonomous/pass-check.json"


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["source", "inventory", "gap", "invalid-key"])
async def test_preflight_halts_before_execution(change):
    feature = Feature.model_validate_json(EXAMPLE.read_bytes())
    reads = []
    calls = []

    async def snapshot(key):
        reads.append(key)
        if change == "source" and len(reads) > 1:
            return feature.model_copy(update={"revision": "superseded"})
        return feature

    async def discover(plan):
        calls.append(plan.ref)
        if change == "gap":
            return Inventory((), (), (Gap(reason="missing", ref="availability"),))
        binding = Binding(
            capability="availability",
            operation="garden.preview",
            definition_sha256=digest(len(calls) if change == "inventory" else 0),
        )
        return Inventory((binding,), (), ())

    @asynccontextmanager
    async def denied(prepared):
        pytest.fail("A blocked candidate must never initialize an executor")
        yield

    agent = FeatureAgent(snapshot, TableDesigner(), discover, denied)
    if change == "gap":
        assessment = await agent.run(feature.key, "first")
        assert assessment.result is None and assessment.gaps[0].reason == "missing"
        assert len(reads) == 1
    else:
        with pytest.raises(RuntimeFailure) as exc:
            await agent.run("elsewhere" if change == "invalid-key" else feature.key, "first")
        assert (
            exc.value.code
            == {"source": "SOURCE_MOVED", "inventory": "INVENTORY_MOVED", "invalid-key": "SOURCE_SCOPE"}[change]
        )
