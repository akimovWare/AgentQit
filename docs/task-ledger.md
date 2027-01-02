# Durable work for a local agent

The experimental [direct planner](obligation-planning.md) records a task before
asking a provider for its first decision. The
[warehouse example](../examples/autonomous/obligations.py) exercises this
path through `qa_autonomous.adapters.tasks.run_task`. Use a private directory
per trusted owner, a host-scoped registry and a stable project and request ID.
The host authenticates that owner and controls all write access. These Python
objects are private to the host. Never expose the store or its proposals to
a provider or an unauthenticated client.

For project snapshots, event cursors, worker assignments and bounded QA
decisions see the [local host guide](work-host.md). Existing work databases
require an [explicit upgrade](#upgrade-a-v1-work-database).

## Which store answers which question?

| Question | Authority |
| --- | --- |
| What was requested? | `<state>.work.db` holds the redacted task, source key, revision and hash, input fingerprint and approved requirement IDs with source revisions. |
| Why did planning stop? | The same database holds the planning attempt, status and reason. A validated proposal includes private decisions, prompt hashes and usage. A coverage gap retains this proposal without creating an execution. |
| What remains? | The work database holds numbered plans, cards, prerequisite edges, requirement links and references to verified results. |
| What happened during execution? | The original `<state>` SQLite cycle journal owns observations, review, execution state and immutable reports. Read a report with `SQLiteCycles.report(project, request_id)`. |

The work tables belong to `qa_runtime`. Other roles can provide their own
`Submission`, `Decision` and `Progress`. The QA adapter freezes objectives,
checks predicted values, restricts the reader and links evidence from the
published audit. Only the QA audit decides a verdict. A card with verified
FAIL evidence can be done. The execution report's usage covers execution.
Count planning from the proposal separately. Treat unavailable usage as unknown.

## Retry and recovery

1. Supply approved nonsecret fields only. Register sensitive strings with
   `SecretRedactor` before submission. The provider remains caller-owned.
2. `SQLiteWork.begin` commits one planning attempt for a project and request.
   Only the caller receiving `new=True` may dispatch. Reusing the ID with
   changed task, source, profile, policy, provider pin or catalog rejects
   the request. Keep the tokenizer and redaction policy stable during replay.
3. Inspect `outcome.work.status`. A duplicate arriving during `planning`
   returns the pending task. After a crash the provider outcome may be
   unknown. Reconcile it with the operator before using a fresh ID.
   There is no automatic expiry or retry. For `declined`, inspect
   `work.reason` and any `coverage.gaps`. No observations run.
4. For `planned`, the host replays the sanitized recording locally and
   attaches the cycle ID before the first observation. Call `run_task` again
   with identical inputs to resume. `steps` limits execution for a call.
   If the process stops after report publication, the same call links
   results from the verified report without repeating reads or review.
   The two files have separate transaction boundaries. An attached cycle
   that disappears or changes identity stops recovery.
5. Back up and restore the pair together with writers stopped. Preserve
   private permissions and all sidecars. Keep one compatible runtime per
   backup. A missing ledger can lose all history of attempts that stopped
   before execution. Never delete a ledger to retry planning.

## Inspect or revise work

After running the warehouse example, these calls can be made in an async host.

```python
from pathlib import Path
from qa_autonomous.adapters.tasks import ledger
from qa_runtime.work import Finding, Key

work = ledger(Path(".agentqit/planning.db"))
key = Key(project="warehouse", request_id="expiry")
current = await work.get(key)
events = await work.history(key)
initial = await work.plan(key, 1)
pending = current.open_requirements
states = {card.id: current.state(card.id) for card in current.cards}
result = next(r for r in current.results if r.card == "onhand")
command = Finding(command_id="investigate-stock", expected_version=current.version,
                  parent=result.card, fact=result.fact, title="Check the inventory adjustment")
receipt = await work.apply(key, command)
await work.aclose()
```

Save the exact command to retry it. SQLite commits a state change, an event
and a command receipt in one short write transaction. A retry returns the
original receipt before comparing plan versions. A changed payload under
the same command ID conflicts. A second command for the same finding links
to the same child. A different title for that fact conflicts.

`Revision` accepts a replacement tuple of cards, a reason and an expected
plan version. Parentage groups work. Only prerequisites gate readiness.
The store rejects dangling edges, cycles in either graph, loss of requirement
links, edits to completed or derived cards and unverified origins. The host
must verify evidence before recording progress. A finding must point to a
recorded fact of its parent in this task.

This is single-host bookkeeping. Plan edits do not authorize new reads.
The prepared cycle executes the original approved plan only. A different
version cannot resume an unfinished cycle. Finish or reconcile execution
before editing. A follow-up after publication leaves the original verdict
intact and requires a separate decision to execute. The host can assign
follow-up work through the [worker API](work-host.md#assign-work).

## Upgrade a v1 work database

New work databases use schema version 2. An existing version 1 work file
returns `WORK_UPGRADE_REQUIRED` until the operator upgrades it. Finish
active work, stop all hosts, and make a verified private backup of the file
pair with any sidecars. Run this from the matching environment on the work
file only. Substitute the actual private work file for the example.

```sh
export QA_CLI_WORK_STORE="$PWD/.agentqit/planning.db.work.db"
python - <<'PYTHON'
import asyncio
import os
from pathlib import Path
from qa_runtime.adapters.sqlite_work import SQLiteWork

asyncio.run(SQLiteWork(Path(os.environ["QA_CLI_WORK_STORE"])).upgrade())
PYTHON
```

The transaction adds opaque event positions, worker and budget tables.
It preserves the original task IDs, plans, command receipts and event order.
Running it again is safe. Verify the board and history before restarting.
For rollback, stop all writers, retain the changed files and restore the
original backup pair with a compatible version. Do not downgrade in place.
The execution journal and published bundles keep their existing format.

## Trial import of historical reports

Use a stopped, private, single-owner backup with the same compatible build.
Follow the [backup rules](compatibility.md#session-journal-backup-and-rollback).
Leave live files alone. If a sidecar exists, recover a clean copy with the
original runtime first. Never remove a sidecar to force a scan.

```python
from qa_autonomous.adapters.history import trial_import

inventory = await trial_import(backup, instance="local", owner="operator")
await trial_import(restored_copy, instance="local", owner="operator", expected=inventory)
```

The dry run builds an in-memory reference catalog using a read-only SQLite
connection. `runs` includes owner information. The owner of `cycle_log`
comes from the host's private backup scope. Choose a stable instance ID.
The scan verifies IDs, positions, available checksums, final state, JSON,
Markdown and the manifest. It stops on an open run, an inconsistent bundle
or a changed inventory. No historical work, planning costs or observations
are inferred. The original readers remain available. There is no automatic
migration or write to either database.
