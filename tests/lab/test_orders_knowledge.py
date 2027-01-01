"""Load the packaged map through the same entry point as a product client."""

import json
import shutil

import pytest

from examples.orders.src import qa_product_orders as orders
from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure


def test_orders_map_is_a_versioned_guide_without_a_second_catalog():
    knowledge = orders.product_knowledge()
    assert knowledge.api_version == "qa.knowledge/v1" and knowledge.version == "1.0.0"
    assert [(entity.id, entity.states) for entity in knowledge.entities] == [("order", ("CREATED", "CANCELLED"))]
    assert {source.id: source.version for source in knowledge.sources} == {
        "orders-requirements": "1.0.0",
        "orders-demo-openapi": "1.0.0",
    }
    assert {feature.id: feature.operations for feature in knowledge.features} == {
        "order.read": ("orders.list", "orders.get"),
        "order.create": ("orders.create",),
        "order.cancel": ("orders.cancel",),
    }
    lifecycle, guide = orders.product_plugin().guides
    assert lifecycle.id == "orders-lifecycle"
    assert (
        lifecycle.operation_ids
        == guide.operation_ids
        == ("orders.list", "orders.get", "orders.create", "orders.cancel")
    )
    assert guide.id == "orders-knowledge" and guide.payload == knowledge.model_dump(mode="json", by_alias=True)
    assert guide.payload == json.loads((orders.ROOT / "knowledge.json").read_bytes())


@pytest.fixture
def product(tmp_path, monkeypatch):
    for file in ("knowledge.json", "openapi.json", "operations.yaml", "requirements.md"):
        shutil.copyfile(orders.ROOT / file, tmp_path / file)
    monkeypatch.setattr(orders, "ROOT", tmp_path)
    return tmp_path


def assert_rejected():
    with pytest.raises(RuntimeFailure) as failure:
        orders.product_plugin()
    assert failure.value.exit_code == ExitCode.INVALID_INPUT
    assert failure.value.code == "KNOWLEDGE_INVALID"


@pytest.mark.parametrize(
    "change",
    [
        {"entity": "other"},
        {"states": ["REFUNDED"]},
        {"states": ["CREATED", "CREATED"]},
        {"source": "missing"},
        {"source": "orders-demo-openapi"},
        {"requirements": ["req-5"]},
        {"contract": "orders-requirements"},
        {"operations": ["orders.missing"]},
        {"id": "order.cancel"},
        {"template": "unsupported"},
    ],
)
def test_invalid_feature_stops_plugin_loading(product, change):
    path = product / "knowledge.json"
    raw = json.loads(path.read_bytes())
    raw["features"][0].update(change)
    path.write_text(json.dumps(raw))
    assert_rejected()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"qa.knowledge/v1"', '"qa.knowledge/v2"'),
        ('"orders"', '"other"'),
        ('"version": "1.0.0"', '"version": "1.0.0", "version": "1.0.0"'),
        ('"id": "orders-requirements"', '"id": "orders-demo-openapi"'),
        ('"kind": "requirements"', '"kind": "contract"'),
        ('"kind": "contract",', '"kind": "contract", "unknown": true,'),
    ],
)
def test_invalid_map_stops_plugin_loading(product, old, new):
    path = product / "knowledge.json"
    path.write_text(path.read_text().replace(old, new, 1))
    assert_rejected()


@pytest.mark.parametrize("file", ["requirements.md", "openapi.json"])
def test_missing_or_changed_sources_stop_plugin_loading(product, file):
    path = product / file
    path.write_bytes(path.read_bytes() + b"\n")
    assert_rejected()
    path.unlink()
    assert_rejected()


@pytest.mark.parametrize(
    "change",
    [
        {"artifact": "other"},
        {"version": "2.0.0"},
        {"checksumSha256": "0" * 64},
        {"operationId": "orders.missing"},
    ],
)
def test_drift_in_the_authoritative_catalog_stops_plugin_loading(product, change):
    path = product / "operations.yaml"
    data = json.loads(path.read_bytes())
    data["operations"][0]["contractRef"].update(change)
    path.write_text(json.dumps(data))
    assert_rejected()
