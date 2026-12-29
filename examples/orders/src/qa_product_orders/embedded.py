"""Run with python -I -m qa_product_orders.embedded after installing both wheels."""

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from qa_runtime.api import API_VERSION, AgentQit, ResultStatus


@contextmanager
def orders_workspace() -> Iterator[Path]:
    """Use only the installed Orders plugin and a disposable local workspace."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "agentqit.yaml").write_text(
            "apiVersion: agentqit/v1\nname: orders-example\nproduct: orders\n", encoding="utf-8"
        )
        (root / "profile.yaml").write_text(
            "environment: qa\nservices:\n  orders:\n    baseUrl: https://orders.example.invalid\n", encoding="utf-8"
        )
        yield root


async def inspect_orders() -> dict:
    """Load the installed catalog via its entry point. No demo server or secrets required."""
    with orders_workspace() as root:
        async with AgentQit(root, env={}) as client:
            matches = await client.search("orders.get")
            operation = await client.describe(matches.operations[0].id)
            order_id = operation.parameters["order-id"]
            plan = await client.plan(operation.id, {"order-id": "00000000-0000-4000-8000-000000000001"})
            if plan.status != ResultStatus.SUCCESS:
                raise RuntimeError(f"Offline plan failed: {plan.error.code}")
            return {
                "api": API_VERSION,
                "operation": operation.id,
                "order_id": {"type": order_id.value_type, "format": order_id.format, "required": order_id.required},
                "plan": plan.result,
            }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(inspect_orders())))
