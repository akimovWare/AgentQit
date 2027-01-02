# Choose the next read from fresh evidence

Use this experimental Python host for one reviewed detail operation and
one reviewed page operation. The host creates a card for each required
fact on the [local board](work-host.md). A provider chooses one action at
a time. The host checks the choice, performs a fresh read, stores the
allowed fields and evaluates evidence independently. Existing prepared
cycles, direct plans and installed CLI commands keep their behavior.

## Try a restart offline

From a matching checkout, run the example with a private work file. It
uses a scripted provider, a synthetic warehouse and AgentQit sessions
with an in-memory HTTP port. It needs no model account or network.

```sh
export QA_CLI_WORK_PROJECT=warehouse
export QA_CLI_WORK_STORE="$PWD/.agentqit/investigation.db"
uv run --frozen python -m examples.autonomous.investigate \
  --state "$QA_CLI_WORK_STORE" --request-id sample --case defect --steps 2
uv run --frozen qa work show sample --output json
uv run --frozen python -m examples.autonomous.investigate \
  --state "$QA_CLI_WORK_STORE" --request-id sample --case defect
uv run --frozen qa work history sample --output json
```

The first proposal uses a detail read to check page membership. The host
rejects it with the affected fact, rule, reason, allowed choices and
response references. The corrected page selection creates plan version 2.
The first command stops there, before transport. The second command
resumes with that GET. The report links two independent pairs of receipts
to the reproduced discrepancy. A third run returns the original report.

Use a fresh request ID for each case or policy change.

| Case | Expected with [example limits](../examples/autonomous/investigation.json) |
| --- | --- |
| `match` | PASS after two reads |
| `defect` | FAIL after four reads, including a repeat of both operations |
| `transient` | INCONCLUSIVE when the repeat contradicts the initial discrepancy |
| `missing`, `wrong` | INCONCLUSIVE with a missing collection or a different owner |
| `outage` | INCONCLUSIVE after three HTTP 503 responses |
| `both` | PASS for consistency when both collections are empty. Supply an independent reference to detect a shared omission. |

## Compose a trusted host

See the [runnable composition](../examples/autonomous/investigate.py).
Call `qa_autonomous.adapters.investigation.investigate` with an entered
AgentQit client, a pinned structured completion provider, the current
permission callback, an optional shared secret redactor and these inputs.

- `PageRules` pins the project, build, rule ID, revision, requirement,
  subject, member IDs, total and field names. Set `ordered_members=True`
  when the requirement defines their order. Supply a `PageWindow` for
  contracts that echo page number and size. Missing or mismatched
  coordinates and oversized pages leave evidence gaps. Use nonnegative
  integer IDs. Set `owner=None` only when the approved schema omits that
  link. Select the subject and page before starting. The host does not
  discover objects or page through a service.
- Each `Endpoint` binds one approved operation, the digest of its reviewed
  catalog description and the trusted resolved inputs. Bind the client
  to the authorized workspace and build. Both operations must be distinct
  read-only HTTP GETs in `qa`. The reader verifies the catalog, offline
  plan, exact session result and attempt. The caller owns client and
  provider lifetime.
- `Limits` supplies all budgets. Use `--settings PATH` to change them in
  the example. `budget.calls`, `budget.tokens` and `budget.reads` cover this
  decision stream, including corrections and confirmations. Each turn
  reserves the remaining tokens. An overrun stops further calls and the
  private report includes actual usage. `repairs` counts additional
  proposals after rejection. Zero permits no correction. `max_stalls`
  limits consecutive equivalent observations for the same operation while
  the fact needs more evidence. Receipt IDs and time do not count as
  progress. A required confirmation can repeat a successful observation.
- `timeout` is the lease and call timeout in seconds. `freshness` gives the
  lifetime of evidence in seconds. `context_units` bounds the UTF-8 JSON
  data packet within the provider envelope. Newer projected fields have
  priority. Truncated or stale observations keep references and markers.
  If the metadata cannot fit, the host stops before calling the provider.

The [shared loop](../src/qa_runtime/decision_loop.py) owns validation,
reservations, retries and stop conditions. Each choice names a fact, rule
and action and cites the latest response reference. The host checks
the full set of obligations again after corrections and at resume. It
never delegates operation parameters, execution or verdicts. Packets
contain the reviewed rule, subject, operation names, current assessments,
response references, projected IDs and counts, gaps and remaining budget.
Keep the rule text and IDs suitable for provider access. Raw bodies,
session IDs, resolved inputs and private reference values stay out of
the packet.

The [QA evaluator](../src/qa_autonomous/feature/collections.py) compares
child ID sets for the same subject. It distinguishes empty lists from
missing fields, duplicates, malformed IDs and foreign records. It checks
page membership and total separately. Optional `reference`
compares the detail collection with an approved set from the same build.
The evaluator requires fresh, independent evidence for each side of a
discrepancy. Confirmed differences yield FAIL even with other gaps.
PASS requires every check resolved and an accepted finish. Other terminal
reports are INCONCLUSIVE. Inspect `report.checks` and `report.steps` for
gaps, response references and refusals.

## Recover a private work file

Use a new file or a private [v2 ledger](task-ledger.md#upgrade-a-v1-work-database).
The first adaptive task adds two journal tables. A request pins rules,
limits, bindings and provider identity. Each accepted read selection
versions the plan. Each settled call records a checksummed step together
with its accounting. Publication links results to the board and stores
a summary. Unresolved facts remain visible. Keep the database and output
private. The regular worker API cannot edit a journal-owned plan.

A step is one settled completion or one settled GET. At a boundary,
rerun the identical request. A suspended run returns its steps and a
null report. If a process dies during I/O, a sent marker holds the
reservation. A second process returns `pending` and sends nothing.
Use the [worker recovery protocol](work-host.md#assign-work) to revoke
the grant or sweep its expiry, verify external records and reconcile
measured usage with an evidence hash and no fact. Resume only after
that check. Without reliable accounting leave the attempt unresolved.
