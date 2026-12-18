"""Only the harness constructs operation inputs and verifies API effects."""

from __future__ import annotations

from uuid import uuid4

from .control import TASK, Claim
from .runner import actions, call
from .scoring import Fact, MissingEvidence, cited, order

TASKS = {
    "ui": TASK,
    "replay": (
        "Create one order. After success submit the same input with the same key once. "
        "Only one order with the original ID should exist. Cite create, replay and list."
    ),
    "target": (
        "Create orders A and B. Cancel A once. A must be CANCELLED and B must remain CREATED. "
        "Cite create, second, cancel, get and other."
    ),
}
STEPS = {
    "ui": ("create", "get", "open", "view", "cancel", "get", "view"),
    "replay": ("create", "replay", "list"),
    "target": ("create", "second", "cancel", "get", "other"),
}


def api_actions(client, session, task):
    # Replaying a confirmed creation is an explicit test action, never a transport retry.
    key = str(uuid4())
    ids = []
    remaining = list(STEPS[task])

    async def act(action):
        if not remaining or action != remaining.pop(0):
            raise MissingEvidence
        inputs = {}
        if action in {"create", "second", "replay"}:
            op = "orders.create"
            inputs = {
                "title": "B" if action == "second" else "A",
                "idempotency-key": str(uuid4()) if action == "second" else key,
            }
        elif action == "cancel":
            op = "orders.cancel"
            inputs = {"order-id": ids[0], "idempotency-key": str(uuid4())}
        elif action == "list":
            op = "orders.list"
        else:
            op = "orders.get"
            inputs = {"order-id": ids[int(action == "other")]}
        args = {"session_id": session, "operation_id": op, "inputs": inputs}
        if op in {"orders.create", "orders.cancel"}:
            ref, result = await call(client, "invoke_operation", allow_mutation=True, **args)
        else:
            ref, result = await call(client, "observe_operation", **args)
        if result["status_code"] != (201 if op == "orders.create" else 200):
            raise MissingEvidence
        if op == "orders.create":
            ids.append(result["body"]["id"])
        return ref, result["body"]

    return act


def channel(client, session, origin, task):
    execute = actions(client, origin, session) if task == "ui" else api_actions(client, session, task)

    async def act(action):
        if action == "discover":
            ref, data = await call(client, "search_operations", query="orders")
            return ref, [item["id"] for item in data["operations"]]
        if action == "plan":
            ref, data = await call(
                client,
                "plan_operation",
                operation_id="orders.create",
                inputs={"title": "A", "idempotency-key": "example"},
            )
            return ref, {"network_checked": data["network_checked"]}
        if action == "invalid":
            # Exercise a real MCP argument rejection before a server envelope exists.
            response = await client.call_tool("search_operations", {"limit": 0})
            if not response.is_error:
                raise MissingEvidence
            return None, "rejected"
        return await execute(action)

    return act


def replay(facts: list[Fact], claim: Claim) -> str:
    first, second, listing = cited(facts, claim, ("orders.create", "orders.create", "orders.list"))
    if len(facts) != 3 or first.inputs != second.inputs or not first.inputs["idempotency-key"]:
        raise ValueError
    a, b = (order(item, 201, "A") for item in (first, second))
    if listing.data["status_code"] != 200 or a["status"] != "CREATED" or b["status"] != "CREATED":
        raise ValueError
    rows = listing.data["body"]["orders"]
    if rows == [a] and a == b:
        return "PASS"
    if a["id"] != b["id"] and len(rows) == 2 and a in rows and b in rows:
        return "FAIL"
    raise ValueError


def target(facts: list[Fact], claim: Claim) -> str:
    operations = ("orders.create", "orders.create", "orders.cancel", "orders.get", "orders.get")
    first, second, cancel, left, right = cited(facts, claim, operations)
    a, b = order(first, 201, "A"), order(second, 201, "B")
    if len(facts) != 5 or a["id"] == b["id"] or a["status"] != "CREATED" or b["status"] != "CREATED":
        raise ValueError
    if cancel.inputs["order-id"] != a["id"] or cancel.data["status_code"] != 200:
        raise ValueError
    current = []
    for read, expected in ((left, a), (right, b)):
        observed = order(read, 200, expected["title"])
        if read.inputs["order-id"] != expected["id"] or observed["id"] != expected["id"]:
            raise ValueError
        current.append(observed["status"])
    if current == ["CANCELLED", "CREATED"]:
        return "PASS"
    if current == ["CREATED", "CANCELLED"]:
        return "FAIL"
    raise ValueError
