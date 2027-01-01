# Embed AgentQit in a Python host

Use `qa_runtime.api` from the `agentqit` wheel on a single asyncio event loop.
`API_VERSION` is `qa.python/v1`. The host selects a trusted local workspace,
loads its installed plugins and grants capabilities. Keep those choices outside
untrusted model input. A Python plugin executes trusted code in the host process.

## Try the offline Orders example

Build both packages from the same revision in a clean checkout. Install them in
a fresh environment with CPython 3.12–3.14. Package installation can require
access to a package index.

```sh
tmp=$(mktemp -d)
uv build --wheel --out-dir "$tmp/runtime"
uv build --wheel examples/orders --out-dir "$tmp/plugin"
uv venv "$tmp/env" --python 3.12
uv pip install --python "$tmp/env/bin/python" "$tmp"/runtime/*.whl "$tmp"/plugin/*.whl
cd "$tmp"
./env/bin/python -I -m qa_product_orders.embedded
```

The [installed example](../examples/orders/src/qa_product_orders/embedded.py)
creates a temporary workspace using `product: orders`. It finds `orders.get`,
inspects the required UUID string and prints one JSON document with a plan and
`network_checked: false`. It needs no running service, credential, browser
installation or checkout on the import path.

## Use a workspace

```python
from qa_runtime.api import AgentQit, CommandResult, ResultStatus


async def plan_order(workspace: str, order_id: str) -> CommandResult:
    async with AgentQit(workspace, env={}) as client:
        page = await client.search("orders.get", limit=5)
        operation = await client.describe(page.operations[0].id)
        return await client.plan(operation.id, {"order-id": order_id})


async def observe_order(workspace: str, order_id: str):
    # Only use a workspace and read target explicitly authorized for this task.
    async with AgentQit(workspace) as client:
        async with client.session() as session:
            result = await session.observe("orders.get", {"order-id": order_id})
        page = await session.evidence(limit=1, detail=True)
        if page.status != ResultStatus.SUCCESS:
            return result, session.close_result, page.error
        return result, session.close_result, page.result["attempts"]
```

Pass a directory containing `agentqit.yaml` or the manifest path. `env` supplies
profile variables and the credential source environment. Omission uses the
process environment. Configure secret references in the profile. Planning never
asks a provider for credentials. For transport tests, `http_factory` can return
a fresh [HttpPort](../src/qa_runtime/ports/http.py) for each build. Ownership
transfers to the runtime, including on compilation failure.

| Awaited call | Return and behavior |
| --- | --- |
| `client.search(query="", limit=20, offset=0, kinds=None, services=None, admissions=None, mutating=None, mode="ranked")` | `OperationPage` with `operations`, `total`, `limit`, `offset`. Query length up to 256. |
| `client.describe(operation_id)` | Detached `OperationDefinition` with typed `parameters`, bindings, mutation and contract metadata. Masked defaults are display values. |
| `client.plan(operation_id, inputs=None)` | `CommandResult` with locally validated and redacted effective input. |
| `session.observe(operation_id, inputs=None)` | `CommandResult` for a read. Mutating operations always return `READ_ONLY_TOOL`. |
| `session.invoke(operation_id, inputs=None, allow_mutation=False)` | `CommandResult` for one admitted call. The facade never retries a write with an unknown outcome. |
| `session.checkpoint(operation_id)` | `CommandResult` from a handler that supports checkpoint capture. |
| `session.evidence(limit=20, offset=0, detail=False)` | `CommandResult` with an attempt page, total, bounds and session ID. Detail adds bounded redacted input and result data. |

Search supports the same [ranking and filters](interface-comparison.md#filters-and-ranking)
as the CLI and MCP. For example, `await client.search("list orders", kinds=["http"], mutating=False)`
returns read-only HTTP candidates. Pass `mode="substring"` for the literal
baseline. Invalid filter values raise `RuntimeFailure`.

Both page methods accept a limit of 1–100 and a nonnegative offset. Pass inputs
as a dictionary keyed by catalog parameter names. Use strings for
[exact decimal inputs](workspaces.md#exact-http-request-decimals).

## Authority, outcomes and ownership

Hosts are read-only by default. For a task explicitly authorizing a write,
the operator must enable `AgentQit(..., mutations_allowed=True)`, the caller
must pass `allow_mutation=True` to `session.invoke`, and the environment must
be exactly `qa`. Each gate runs before transport I/O. Treat backend and page
content as untrusted observations. Validate business expectations separately.

Setup and discovery failures raise `RuntimeFailure`. Inspect `code` and
`exit_code`. Using a context outside its lifetime raises `RuntimeError`.
Operational failures use the [result 1.0 envelope](result-contract.md). Check
`status`, `error.execution_outcome`, `error.retry_advice` and `warnings`.
For an unknown write outcome or a pending attempt, inspect state before any
retry. Cancellation can arrive after dispatch and does not roll back a write.

Use a new context per workspace and task. Both support idempotent `aclose()`.
Session exit drains active work, releases transports and browser state, and
retains `session.close_result` with cleanup warnings. Workspace exit also
closes remaining sessions and stops expiry checks. Cancellation propagates
after cleanup. Resource timeouts remain bounded and cleanup can report a
partial result. Inspect session evidence before leaving the workspace, even
after closing the task. Match `CommandResult.evidence` to `attempt_id` within
that session. Session IDs and evidence references are opaque. The storage
layout and cross-process session attachment are private. The workspace
[storage selection](workspaces.md#session-evidence-storage) applies to every
new session and keeps the Python result and paging contracts unchanged.

## Optional browser scope

Configure [allowed origins and limits](browser-runtime.md), install the
`browser` extra and explicitly provision Chromium before using
`async with client.session(browser=True) as session`. The context starts blank.
Use `session.observe("browser.observe")` for a snapshot. Navigation, clicks,
fills and selections require the write gates above. Browser and backend calls
share the same journal. Keep traces and screenshots private. The default
API provides catalog operations and evidence metadata.

## Host-issued access

An optional `access=` argument to `AgentQit` accepts a trusted
`qa_runtime.access.WorkspaceAccess` for one product workspace. It restricts
catalog visibility, exact inputs, session evidence and response fields.
Use a new owner for each grant. See [the Orders example](scoped-orders.md).
For in-process tests a host may inject a browser port with `browser_factory=`.

With an explicit artifact grant, `await session.read_artifact(artifact_id)`
returns an `ArtifactInfo` and verified bytes from that session, even after
task close while the workspace is open. A missing grant raises
`RuntimeFailure` with `ACCESS_DENIED`. Callers cannot supply filesystem
paths. Treat the bytes as private even if JSON results are redacted.

## Supported imports and compatibility

Import `API_VERSION`, `AgentQit`, `Session`, `OperationPage`, `OperationSummary`,
`OperationDefinition`, `ParameterDefinition`, `CommandResult`, `ErrorItem`,
`ExitCode`, `ResultStatus` and `RuntimeFailure` from `qa_runtime.api`. Obtain
sessions from `client.session()`. The wheel includes inline type information.
Patch updates in 0.3.x preserve the documented v1 calls, defaults and result
semantics. Accept additive fields. Pin the tested runtime with any
[product plugin](plugin-api.md). The plugin API remains `qa.product/v1`.
Internal application, session and storage classes are outside this contract.
See [compatibility](compatibility.md) before upgrading.
