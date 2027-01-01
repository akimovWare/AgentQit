# Two clients for one order

A support host can answer “What status does the API report for this order?”
A QA host can investigate [Orders requirement 2](../examples/orders/src/qa_product_orders/requirements.md).
Both use the same product map and catalog. Each host has a private workspace,
profile, service credentials, session manager and evidence store.

## Run the example

From a source checkout, run the [integration tests](../tests/lab/test_orders_clients.py).

```sh
uv run --frozen pytest tests/lab/test_orders_clients.py -m 'not browser'
```

The offline suite uses in-memory HTTP and browser ports. With
[Chromium provisioned](orders-evaluation.md), run the loopback acceptance test.

```sh
AGENTQIT_BROWSER_TESTS=1 uv run --frozen --extra browser pytest tests/lab/test_orders_clients.py -m browser
```

Both variants run with file and SQLite journals. The browser test reads a
seeded order through MCP and checks its visible row and screenshot through
Python. The offline scenarios also cover cancellation and repeated observations.

## Bind one owner at the host boundary

Use matching runtime and Orders wheels. The host must authenticate the
principal, authorize the project and order, and select the trusted manifest
and profile before creating a client. Each manifest in this example uses
`name: shop` and `product: orders`. The installed product supplies its own
catalog. A registry override or project mismatch blocks setup.

```python
from qa_product_orders.access import orders_access, read_fact
from qa_runtime.api import AgentQit

async def support_status(workspace, authorized_id, build):
    access = orders_access("shop", "support", authorized_id, build=build)
    async with AgentQit(workspace, access=access) as client:
        async with client.session() as session:
            response = await session.observe("orders.get", {"order-id": authorized_id})
            fact = read_fact(response, authorized_id)
            return {"id": fact.order_id, "status": fact.status}
```

For a dedicated MCP endpoint, pass the same host-issued policy to
`qa_mcp.server.create_server(workspace_path, access=access)` with a `Path`.
A custom application factory must bind the policy when it constructs
`WorkspaceApplication`. Combining a factory and a separate policy is rejected.
The client cannot choose the policy in a tool call. Use a separate server
per authorization scope. The standard CLI and unscoped server are trusted
operator interfaces.

| Capability | Support | QA for this lab |
| --- | --- | --- |
| Discovery and planning | `orders.get` | `orders.get`, `orders.list`, `orders.cancel` and approved browser operations |
| Order read | Assigned UUID, ID and status | Same fields plus the host's build ID |
| Inventory | Denied | Target status and a digest of the complete set of order IDs |
| Writes | Denied | Explicitly approved cancellation of the assigned ID and navigation to one fixed URL |
| Evidence | Opaque attempt reference, no journal access | Own session's journal, with the projected results |
| Browser and artifacts | Denied | With an explicit UI URL, refresh, observe the row and capture a private screenshot |

The [runtime](../src/qa_runtime/access.py) filters the registry before search
and pagination. Exact input bindings are checked before transport construction.
Invocations require an owned session. Scoped checkpoints are disabled.
Mutation still requires host permission, explicit caller opt-in and the
`qa` environment. Use read-only service credentials for support. Keep each
role's roots and credentials inaccessible to the other principal at the OS
or container boundary. A Python plugin runs with its host's permissions.

The [Orders adapter](../examples/orders/src/qa_product_orders/access.py)
requires HTTP 200, the exact canonical UUID and a known status. A mismatched
response produces `INVALID_OBSERVATION`. For writes this preserves an unknown
outcome and requires a state read before considering any retry. Only the
approved fields reach the result and journal. The host can correlate a
successful read with `OrderFact.attempt_id` and keep that reference out of
a customer-facing response. A missing attempt reference prevents fact creation.

## Review cancellation in QA

Use a dedicated QA session on an isolated fixture, with
`orders_access("shop", "qa", authorized_id, build=build, ui_url=approved_url)`.
The host pins the build for the duration of a session. Start a fresh host
and session on deployment changes. Give the browser a dedicated origin
and account. A screenshot can contain the entire viewport.

1. Read `orders.list` once to capture the CREATED order and inventory.
2. Cancel that order once with an approved idempotency key.
3. Read `orders.get` and `orders.list` again. A matching pair of inventory
   digests checks that the set of IDs stayed stable. This assumes the lab's
   complete, unpaginated list and no unrelated writers.
4. Navigate to the fixed lab URL and observe a fresh snapshot of the same
   page. Bind the row to its UUID and cancel control. After a contradiction,
   refresh and read twice more. Never repeat cancellation for confirmation.
5. Pass the complete, ordered, detailed journal from the trusted host to
   [the QA rule](../examples/autonomous/orders_qa.py).

```python
from examples.autonomous.orders_qa import review_cancellation

decision = review_cancellation(
    await session.evidence(detail=True, limit=100),
    session_id=session.id, order_id=authorized_id, build=build,
)
```

API evidence alone leaves the review `INCONCLUSIVE`. Reused references,
partial pages, wrong subjects and stale builds also prevent a pass. A stable
UI discrepancy or changed inventory can yield `FAIL`. Pass
`require_screenshot=True` to require an owned PNG reference for the observed
page. This evidence option belongs entirely to QA. The rule reads an
existing journal and performs no actions.
