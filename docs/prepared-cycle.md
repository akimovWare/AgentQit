# Resume a prepared Orders check

Use this experimental source example to check [Orders requirement 2](../examples/orders/src/qa_product_orders/requirements.md)
without a model, credentials, a service or a browser. The fixture supplies
the inventory before and after cancellation, an API result and a visible
order row. The host checks the same UUID throughout. It never sends a
cancellation. For an authorized session with actual operation receipts,
see [scoped Orders](scoped-orders.md).

For optional model decisions, direct observations and replay, see the
[supervised cycle](supervised-cycle.md).

## Run from a checkout

Use a private local directory. These commands start one run, yield after
the first check, continue in a new process and read the published bundle.

```sh
uv run --frozen python -m examples.autonomous.orders_cycle --state .agentqit/orders.db --request-id first --steps 1
uv run --frozen python -m examples.autonomous.orders_cycle --state .agentqit/orders.db --request-id first
uv run --frozen python -m examples.autonomous.orders_cycle --state .agentqit/orders.db --request-id first --report
```

Each command prints one standard JSON command result. Read the stable
`result.run_id` inside that envelope. The first response has status
`READY` and a null verdict. The second finishes the three checks with
a total of three reads. Repeating it retrieves the same run. The third
returns `result.report`, `result.markdown` and `result.manifest`.

Use a fresh request ID for each case. Keep the same case when resuming.

| Arguments | Execution | Product | Evidence |
| --- | --- | --- | --- |
| `--request-id first --case pass` | COMPLETED | PASS | Stable inventory and CANCELLED in both API and UI |
| `--request-id second --case defect` | COMPLETED | FAIL | The API reports CANCELLED while repeated UI reads show CREATED |
| `--request-id third --case missing` | BLOCKED | INCONCLUSIVE | UI_UNAVAILABLE, with the inventory and API reads retained |

Use `--wait` to pause at an input boundary without reading or requesting
review. Repeat without the flag to resume. Use `--cancel` for a terminal
stop. A command can succeed even when the product fails. A confirmed
failure remains visible if a later step blocks. A coverage gap, expired
observation or incomplete review prevents a pass.

## Ownership and limits

- The [Orders host](../examples/autonomous/orders_cycle.py) selects the
  approved goal `cancel-order`, requirement excerpt and checksum, catalog
  digest, build, subject, expected values and read bindings. Each capability
  has one mandatory prepared observation. The host projects responses
  through the Orders access policy. This example has no write port.
- The [request](../src/qa_autonomous/feature/cycle_state.py) carries the
  project, goal, request ID and limits. Defaults are 20 reads, three reviews
  and 900 seconds. Unknown goals fail before state creation. Reusing the
  project and request ID with a changed profile or limits fails with
  `REQUEST_CONFLICT`. Run controls such as `--steps` do not change the task.
- The [driver](../src/qa_autonomous/feature/cycle.py) prepares a table
  with `FeatureAgent` and compares its stamp on resume. Only
  [Workflow](qa-workflow.md) selects the stage. The driver executes one
  selected check, verifies the scoped samples through `collect`, and saves
  the updated audit. A matching state needs one read. A discrepancy needs
  two agreeing reads. With mixed passing and failing checks the host
  explores the discrepancy with another observation.
- The reviewer receives a frozen, verified report. Approval binds to its
  digest. A challenge must cite a current passing check and its evidence.
  Only that observation reopens in this independent table. A new sample
  must postdate the challenge. For `FRESH_READ_REQUIRED`, resume after
  the clock advances to the next second. Stale or invalid decisions
  cannot approve the run.

## Recovery and publication

[SQLiteCycles](../src/qa_autonomous/adapters/cycles.py) uses an owner-only
database on one trusted host. Each checkpoint contains the workflow,
pinned inputs, decisions, usage and receipts. The database checks the
latest position and checksum inside a short write transaction. Use one
private database per principal. Checksums detect corruption, and local
file permissions protect the journal. Keep the file private.

The driver claims a read or review before dispatch. A duplicate request
during the claim returns `RUNNING`. If the process disappears, resume after
the 30-second claim expires. The next process retains confirmed checks
and charges the lost reservation, up to two reads or one review. The
deadline can shorten the claim. A superseded response cannot update the
new position. A terminal run cannot accept more observations.

Usage counts charged observation attempts and reviews. A prepared inventory
comparison is one read. Model calls and tokens stay at zero. The terminal
checkpoint, JSON and Markdown are published in one transaction. The
manifest covers the snapshot and both byte streams. Reports preserve
the verdict at completion time even after the evidence expires. Use
the journal references to trace attempts to their action and checkpoint.
