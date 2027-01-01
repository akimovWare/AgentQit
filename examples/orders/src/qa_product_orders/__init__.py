import json
import re
from pathlib import Path

from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.knowledge import Artifact, ProductKnowledge, load_knowledge
from qa_runtime.ports.product import ProductGuide, ProductPlugin, ProductSetup
from qa_runtime.registry import OperationRegistry

ROOT = Path(__file__).parent


def product_knowledge() -> ProductKnowledge:
    try:
        requirements = (ROOT / "requirements.md").read_bytes()
        spec = (ROOT / "openapi.json").read_bytes()
        contract = json.loads(spec)
        operations = frozenset(op["operationId"] for path in contract["paths"].values() for op in path.values())
        sections = frozenset("req-" + item for item in re.findall(r"^(\d+)\. ", requirements.decode(), re.MULTILINE))
        artifacts = {
            "orders-requirements": Artifact("requirements", "1.0.0", requirements, sections),
            "orders-demo-openapi": Artifact("contract", contract["info"]["version"], spec, operations),
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise RuntimeFailure(
            ExitCode.INVALID_INPUT, "KNOWLEDGE_INVALID", "Invalid Orders sources.", source="orders"
        ) from None
    return load_knowledge(
        ROOT / "knowledge.json",
        product="orders",
        registry=OperationRegistry.load(ROOT / "operations.yaml"),
        artifacts=artifacts,
    )


def product_plugin() -> ProductPlugin:
    knowledge = product_knowledge()
    operation_ids = tuple(dict.fromkeys(op for feature in knowledge.features for op in feature.operations))
    return ProductPlugin(
        product_id="orders",
        registry_path=ROOT / "operations.yaml",
        setup=ProductSetup(ROOT / "profile.example.yaml", template_fields=("services.orders.baseUrl",)),
        guides=(
            ProductGuide(
                id="orders-lifecycle",
                purpose="Observe order creation and cancellation across UI and API",
                payload={
                    "states": list(knowledge.entities[0].states),
                    "effects": "Creation allocates an ID; cancellation updates it without adding an order.",
                    "observations": ["Visible order title/status", "Exact API order and list membership"],
                    "limitations": "A completed click or HTTP response does not prove business correctness.",
                    "source": "Packaged requirements.md and openapi.json, version 1.0.0",
                },
                operation_ids=operation_ids,
            ),
            ProductGuide(
                id="orders-knowledge",
                purpose="Resolve Orders features to versioned sources and catalog operations",
                payload=knowledge.model_dump(mode="json", by_alias=True),
                operation_ids=operation_ids,
            ),
        ),
    )
