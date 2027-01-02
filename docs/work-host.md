# Local workers and the project board

Use the [task ledger](task-ledger.md) on one trusted host. The Python host
authenticates each worker, chooses the project and private file, checks
permissions before every dispatch, verifies returned facts and owns the
clock. Keep command objects, attempts, proposals and audits private.
A work assignment grants no product or network permissions.

For a provider that selects one read at a time, use the
[adaptive read host](adaptive-reads.md). Its journal owns dispatch and
plan revisions. The board and recovery methods below use the same file.

## Read a project

Run the [warehouse example](obligation-planning.md#run-the-offline-example)
in a private directory. Configure the local CLI process for one authorized
project. The work database is the companion of the execution journal.

```sh
export QA_CLI_WORK_STORE="$PWD/.agentqit/planning.db.work.db"
export QA_CLI_WORK_PROJECT=warehouse
qa work board --output json
qa work show expiry --output json
qa work history expiry --limit 2 --output json
qa work events --after start --limit 2 --output json
```

The CLI takes no path, project override or worker credentials in these
commands. Environment settings select an operator-owned local scope. Keep
control of the environment and file permissions. A process with filesystem
access can read its own files. Do not expose the CLI as a multi-user service.

The same operations in an asynchronous Python host use an operator-selected
scope. Serialize each view with `model_dump(mode="json", exclude_none=True)`
to obtain the CLI envelope's `result`.

```python
from pathlib import Path
from qa_runtime.adapters.board import Board

board = Board(Path(".agentqit/planning.db.work.db"), project="warehouse")
try:
    page = await board.snapshot()
    task = await board.task("expiry")
    history = await board.events(request_id="expiry", limit=2)
    changes = await board.events(after=page.cursor, limit=2)
finally:
    await board.aclose()
```

- A `work.board/v1` snapshot pairs tasks with an opaque project cursor in
  one read transaction. Tasks include plan version, source revision,
  outstanding requirements, dependencies, assignment state, expiry in UTC
  epoch seconds and fact references. IDs and reason codes must be nonsecret.
  Free text, observations, command keys and grants stay private.
- Continue a snapshot with `--after-request` set to `next_request` and
  `--at` set to its original cursor. Restart on `REFRESH_BOARD`. Task IDs
  sort lexicographically. Page sizes range from 1 to 200.
- A `work.events/v1` page lists changes strictly after the supplied cursor.
  Apply events in order, refresh affected tasks with `show` and save the
  page cursor only after processing the entire page. Repeat while `more`.
  Keep project and per-task history cursors separate. A cursor is opaque
  and does not confer access. For an unavailable position, replace the
  cached view with `reset` and continue paging that snapshot. Discard local
  caches on any change of principal or project.

## Assign work

Use a project-defined budget for each task. Supply actual units for all
three dimensions. Configure reservations, duration and context size in the
host for the selected project and worker. No model-specific coefficients
are inferred. The worker pool is separate from the prepared cycle's existing
planning and execution limits.

For a standalone planned task enable workers **before** any direct
execution. For the warehouse example finish and publish the prepared
cycle first, then add the [follow-up card](task-ledger.md#inspect-or-revise-work)
and enable workers for the follow-up. Keep the original execution ID.
Enabling the pool once disables new unfenced `Progress` commands for this task.

```python
from qa_runtime.work import Claim, EnableWorkers

current = await work.get(key)
await work.apply(key, EnableWorkers(
    command_id="pool", expected_version=current.version,
    execution=current.execution, limit=project_budget,
))
claim = Claim(
    command_id="take1", worker=authorized_worker, expected_version=current.version,
    seconds=lease_seconds, reserve=reservation,
)
grant = (await work.apply(key, claim)).grant
```

A claim chooses the first ready card in plan order or a specific `item`.
The claim and the budget reservation commit together. A competing worker
can claim another independent card. Submitted command IDs are stable retry
keys. A repeated claim returns its original grant, which might have expired.
The host must still perform a fresh dispatch check.

| Command or method | Effect |
| --- | --- |
| `Renew` | Extend a live grant by the specified seconds. |
| `await work.dispatch(key, Dispatch(...))` | Verify item, worker, generation, attempt, phase and expiry under the write lock. Commit the sent marker. Only a return value of `True` permits one call outside the transaction. |
| `Complete` | Record one host-verified fact for a live sent attempt. Charge measured usage and release the unused reservation. |
| `Revoke` | Release an unsent reservation. A sent attempt becomes unknown and retains its budget. |
| `await work.expire(key)` | Sweep deadlines and record events. Schedule this from the host for idle boards. Claims and reconciliation also check deadlines. Reads are passive. |
| `Reconcile` | After checking the external journal, supply its evidence hash and measured usage. Include the confirmed fact to complete the card. Without a fact the host explicitly reopens work. |

Use the original `grant.fence` and a distinct command ID for each operation.
A new owner gets a higher generation. A stale reply cannot close the
card. An unrelated plan edit can proceed while another card is assigned.
An active or uncertain card cannot be removed or edited. Reservations are
hard ceilings. Keep unknown or over-budget usage blocked for operator review.
Never infer zero usage from a timeout. A lost dispatch response, a crash
after dispatch or a lost worker reply requires reconciliation before retry.
There is no distributed transaction with the external system.

## Bound a QA decision

The host resolves a `ContextPolicy` from trusted project and role settings.
Use approved excerpts with separate source IDs where visibility differs.
Granting a rule exposes its complete text, even if an observation described
in that text is withheld. Register sensitive values with the shared redactor.

```python
from qa_autonomous.adapters.context import brief_worker, task_context
from qa_autonomous.feature.context import ContextPolicy

scope = ContextPolicy(
    project="warehouse", build="v1", subject="sample", role="reviewer",
    sources=("rule",), signals=("onhand",), include_questions=False,
    max_units=project_context_limit,
)
turn = await task_context(
    state, request_id="expiry", item=grant.fence.item,
    fence=grant.fence, policy=scope, redactor=redactor,
)
```

`state` is the cycle journal path. The host verifies the task, execution,
source, build, subject, planning reference and applicable grant. The audit
runs over every check before selection. Only `turn.window.data` may reach
the model. The full `turn.audit`, scope and gap records stay with the host.
A fresh audit can find that evidence has expired since publication.
The published report remains unchanged.

The packet includes the card, applicable rules, fresh scoped references,
allowed scalar fields, reasons for missing data, remaining limits and any
worker reservation. It excludes the recording, reader inputs and unrelated
observations. Optional questions are dropped first. An originating fact
has priority over other values. A dropped value keeps its reference and
a `CONTEXT_TRUNCATED` marker. If the required packet cannot fit, the host
receives no data and a `REQUIRED_CONTEXT_TOO_LARGE` gap.

For a leased decision, call `brief_worker` with the same state, request ID,
policy, redactor and fence, a unique `command_id` and an async `receive`
callback. This method performs the dispatch itself. It sends only the
bounded string after the sent marker commits. It returns the callback
result to the host for independent verification and settlement. It never
assigns a verdict. A callback failure leaves the sent attempt outstanding.
The default measure is UTF-8 bytes. Supply a deterministic `count_tokens`
to use model units. The smaller of the context limit and token reservation
bounds the input. The host must also allow for instructions, protocol
overhead and output when sizing the reservation.

Worker scheduling, permission management, automatic replanning and a GUI
remain host concerns. These APIs neither start background agents nor call
a live provider by themselves.
