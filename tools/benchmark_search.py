"""Compare ranked discovery against the original substring search with fixed local labels."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import mean

from qa_runtime.models import RegistryDocument
from qa_runtime.registry import OperationRegistry

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/discovery/relevance.json"
LIMIT = 5


def catalog():
    labels = json.loads(FIXTURE.read_text(encoding="utf-8"))
    operations = []

    def add(identifier, purpose, method):
        mutating = method != "GET"
        operations.append(
            {
                "id": identifier,
                "purpose": purpose,
                "mutating": mutating,
                "admission": "agent-mutate" if mutating else "agent-read",
                "config": {"service": identifier.split(".")[0], "method": method, "path": "/" + identifier},
            }
        )

    for operation in labels["operations"]:
        add(*operation)
    for prefix, purpose in labels["distractors"]:
        for index in range(50):
            add(f"{prefix}-{index:03}", f"{purpose} for region {index:03}", "GET")
    assert len(operations) - len(labels["operations"]) == 500
    document = RegistryDocument.model_validate(
        {"apiVersion": "qa.runtime/v1", "kind": "OperationRegistry", "operations": operations}
    )
    return OperationRegistry(document), labels["queries"]


def score(registry, labels, mode):
    cases = []
    recalls = []
    for label in labels:
        page = registry.search_page(label["query"], limit=LIMIT, mode=mode)
        # Measure the same public result object in each mode without a variable
        # command envelope, tool framing or product-specific parameter lists.
        size = len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode())
        ids = [item["id"] for item in page["operations"]]
        relevant = set(label["relevant"])
        found = relevant.intersection(ids)
        if relevant:
            recalls.append(len(found) / len(relevant))
        cases.append(
            {
                "query": label["query"],
                "relevant": label["relevant"],
                "ids": ids,
                "wrong_first": bool(ids and ids[0] not in relevant),
                "irrelevant_ids": [identifier for identifier in ids if identifier not in relevant],
                "missing_ids": sorted(relevant - found),
                "page_bytes": size,
            }
        )
    return {
        "macro_recall_at_5": round(mean(recalls), 6),
        "positive_queries": len(recalls),
        "wrong_first": sum(case["wrong_first"] for case in cases),
        "unanswered_positive": sum(not case["ids"] and bool(case["relevant"]) for case in cases),
        "irrelevant_at_5": sum(len(case["irrelevant_ids"]) for case in cases),
        "page_bytes": sum(case["page_bytes"] for case in cases),
        "cases": cases,
    }


def benchmark():
    registry, labels = catalog()
    return {
        "schema_version": "qa.search-benchmark/v1",
        "catalog_operations": len(registry.ids()),
        "distractors": 500,
        "queries": len(labels),
        "limit": LIMIT,
        "substring": score(registry, labels, "substring"),
        "ranked": score(registry, labels, "ranked"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New local JSON report path")
    args = parser.parse_args()
    report = benchmark()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


if __name__ == "__main__":
    main()
