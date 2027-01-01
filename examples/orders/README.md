# Orders Lab

A synthetic loopback-only UI/API for AgentQit. The runtime has no knowledge of
this application's order rules. Expectations live in
[requirements.md](src/qa_product_orders/requirements.md); the catalog is pinned to
[the included contract](src/qa_product_orders/openapi.json).

## Support and QA clients

Run the [two-client example](../../docs/scoped-orders.md) to check access
to a single order, compare Python with MCP and review cancellation against
API, UI and inventory evidence. The [adapter](src/qa_product_orders/access.py)
publishes observations. The [QA rule](../autonomous/orders_qa.py) chooses
the required evidence. The smaller example below demonstrates reassessment
of two individual status checks.

## Review a cancellation offline

From the repository root with uv and Python 3.12–3.14, run both local packages
together. If uv needs to download dependencies, omit `--offline` once.

```sh
uv run --offline --no-project --with-editable .,./examples/orders -m qa_product_orders.review
```

[Requirement 2](src/qa_product_orders/requirements.md) says both the API and
the UI must show `CANCELLED`. The [example](src/qa_product_orders/review.py)
cancels a fictional notebook order once and reads it back through the installed
Orders plugin. The API uses the lab's in-memory state. **All UI snapshots are
synthetic.** No server, browser or credentials are needed.

| Observation | Resolved | Passed | Verdict |
| --- | --- | --- | --- |
| API and UI-1 show CANCELLED | 2/2 | 2/2 | PASS |
| UI-2 shows CREATED, reopening only the UI check | 1/2 | 1/2 | INCONCLUSIVE |
| UI-3 and UI-4 both show CREATED | 2/2 | 1/2 | FAIL |

A failure resolves a question without passing it. The [review rule](src/qa_product_orders/reassessment.py)
keeps the original decision and requires two fresh, agreeing reads after a conflict.
It ignores repeated references, older or equal sequence numbers and facts from a
different source, build or order. Reviewing evidence leaves the cancellation in place.

Append `--json` for the decision journal. The example matches both operations to
their attempt IDs in `Session.evidence(detail=True)` before deleting the temporary
workspace. Each operation runs once, so its name serves as a stable reference.
The example supplies the verdict. The intentional `FAIL` exits successfully.

## Start locally

From the AgentQit repository, with Python 3.12+ and uv:

```sh
uv sync --frozen --extra browser
uv run qa browser install --headless-only
uv run python examples/orders/src/qa_product_orders/demo.py
```

Open `http://127.0.0.1:8765`. The server binds only to loopback. Its CLI retains
synthetic records in `.agentqit/orders-demo/records.json`; delete them only when
you intentionally want a fresh demonstration.

The supplied [workspace](agentqit.yaml) points to this local service. It can be
inspected without network access:

```sh
uv run qa workspace list --workspace examples/orders
uv run qa workspace doctor orders.get --workspace examples/orders
uv run qa workspace plan orders.create --workspace examples/orders \
  --param title=Sample --param idempotency-key=sample-delivery
```

## Connect an agent

Configure your MCP host to launch the checkout's `.venv/bin/agentqit-mcp` with:

```text
--workspace /absolute/path/to/agentqit/examples/orders
```

This default is read-only. For a task explicitly authorizing synthetic writes in
this local demo, the operator may additionally enable the server's mutation flag.
Each mutating call also requires caller opt-in and `environment: qa`. The fixture
is a loopback service with synthetic data.

Example task for an agent:

> Verify order creation and cancellation against the packaged requirements. Use
> only the local Orders Lab workspace. This task authorizes creating and cancelling
> one synthetic order. Capture baseline, operate the UI, observe the exact order
> through the API, and compare visible state with requirements. Keep the created
> record and report its ID, status, evidence references, and any limitations.

The agent opens a browser-enabled session, navigates within the declared origin,
and observes the page. Element actions use references from the latest observation.
After each action, observe again. Use the same session ID for API operations so
their facts are saved with the browser evidence. A successful click is not proof
that the order reached its expected state.

Use `screenshot` for a masked viewport image and local PNG reference. Closing the
session finalizes its private Playwright trace. The session's journal and artifacts
remain under this workspace's `.agentqit/runs/`. Do not commit or publicly share
auth state or unreviewed traces/screenshots.

## Deliberate frontend defect

Restart the demo with `--defect-ui` to display stale CREATED status after a
successful backend cancellation. The expected status is CANCELLED in both UI
and API. Compare their observations to identify the discrepancy.

## Product knowledge

The [map](src/qa_product_orders/knowledge.json) connects order creation,
reads and cancellation to the catalog, requirements and pinned OpenAPI file.
The plugin validates these links when loading the `orders-knowledge` guide.
Build both wheels from this revision to use the [map reader](../../docs/product-knowledge.md).
The standalone YAML workspace continues to load its catalog directly.

## Independent plugin package

`agentqit-orders` is also a separate distribution exposing the standard
`qa_runtime.products` entry point. The local workspace does not require its
installation. To test packaged plugin discovery in the development environment:

```sh
uv pip install --python .venv/bin/python --no-deps -e examples/orders
uv run qa product list --output json
uv run qa product validate --product orders --output json
```

For release verification, build/install this example's wheel alongside AgentQit
in a fresh environment outside both source directories. Browser dependencies and
binaries remain an explicit optional installation.

## Offline Python host

After installing both wheels from this revision, run the following outside
the checkout in the installation environment.

```sh
python -I -m qa_product_orders.embedded
```

The [standalone consumer](src/qa_product_orders/embedded.py) uses the
[Python API](../../docs/python-api.md) and the installed Orders entry point.
It inspects the UUID input and prints a plan for `orders.get` without starting
the demo service, retrieving credentials or launching a browser.
