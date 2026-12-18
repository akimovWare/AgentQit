# Result contract

CLI JSON output is exactly one `CommandResult` document. Its `schema_version` is
`1.0`. Diagnostics must not corrupt stdout. The same facts and errors are reused
by application adapters. The [Python API](python-api.md) returns typed envelopes
with opaque evidence attempt IDs. MCP protocol framing is a separate transport layer.
`--help` and `--version` produce discovery text rather than operation results.

## Execution and observations

The outer `status` describes execution: `success`, `failure`, `timeout`, `blocked`,
or `partial`. It does not establish whether a business requirement is satisfied.
An HTTP 500 received from a backend can be a successful observation with
`result.status_code: 500`. The agent compares that fact with the task's expectation.

Stable fields include `command`, `exit_code`, `run_id`, `environment`, `started_at`,
`finished_at`, `duration_ms`, `result`, `error`, `correlation`, `evidence`, and
`warnings`. JSON rendering may omit null fields. Correlation includes a W3C trace
ID and traceparent when execution generates them.

Each workspace invocation gets one run ID and trace context before dispatch. The
handler, outgoing HTTP `traceparent` header, returned envelope and completed task
journal entry share that identity. The configured environment and correlation
survive both a handler timeout and the overall workspace deadline. Rejection
before dispatch can have no trace and carries no evidence of an external effect.

| Exit code | Meaning |
| --- | --- |
| 0 | Execution completed |
| 2 | Invalid input or configuration |
| 3 | Assertion failure category reserved by the contract |
| 4 | Environment or transport unavailable |
| 5 | Authentication or authorization failure |
| 6 | Internal error |
| 7 | Execution blocked |
| 8 | Partial-result category |

Do not infer a business pass/fail from an exit code alone. Timeout errors may use
an environment/authentication exit category and `status: timeout`.

## Error and mutation outcomes

`ErrorItem` includes a machine-readable `code`, safe `message`, optional `source`,
`operation`, `http_status`, `details`, `hint`, `documentation`, and retry metadata.
Unexpected exceptions are normalized without exposing arbitrary exception text.

`execution_outcome` is one of:

- `not_sent`: the effect was not sent, including admission/input rejection.
- `confirmed`: a transport outcome is known; inspect the facts before concluding.
- `unknown`: a mutation might have taken effect despite a missing response.

`retry_advice` can be `read_state_first`, `same_key_only`, `safe`, or `do_not_retry`.
Unknown mutation outcomes are not automatically retryable. A durable pending
journal record is also not proof that repeating an action is safe.

Mutation admission happens before I/O. Mutating operations require explicit
`--allow-mutation` and exact `environment: qa`; catalog admission labels remain
discovery metadata rather than an independent authorization system.

The workspace/MCP application also has an operator-controlled mutation capability.
A caller's `allow_mutation` argument cannot enable it. The workspace budget wraps
authorization and execution; an uncertain write timeout remains `unknown` and
requires state inspection. The separate read-only MCP tool rejects mutating IDs.

If the workspace deadline expires after a possible write, `OPERATION_TIMEOUT`
returns exit 4 and `status: timeout` with `execution_outcome: unknown`,
`retryable: false` and `retry_advice: read_state_first`. Use the original run and
trace IDs to investigate. External cancellation propagates to the caller and
can leave a pending attempt without a completion.

## Transport facts

- HTTP returns `status_code`, public/redacted `headers`, and `body`. A configured
  `responseBodyFields` allowlist is fail-closed; an incompatible response shape
  produces a `projection_error` rather than exposing the original body.
- Database observations return declared, bounded rows and counts. Empty results
  are observations; the caller establishes whether absence is expected.
- Kafka publishing reports topic/partition/offset. Consumption reports records
  and bounded observation diagnostics. Offset observations expose the committed
  **next** offset; a missing offset is null, distinct from zero.
- S3 and Kubernetes results preserve bounded transport facts and diagnostics.
  Consult the selected operation schema for fields and limits.

All free-form result and error fields pass through recursive secret redaction.
Binary representations and strings containing JSON also require redaction. A
redacted or incomplete observation may not support the desired conclusion.

## Browser and task evidence

The result envelope version is 1.0. Browser observations carry session-scoped
page/snapshot/element references, bounded text, truncation markers, diagnostics,
and `content_trust: untrusted`. Navigation, click, fill, and select are mutating;
observe and screenshot are read-only capabilities. A successful action acknowledgment
is not a claim about backend effects.

Session IDs identify task state; `run_id` identifies an individual operation. The
execution context carries the optional task session without adding transport logic
to the engine. Backend/browser calls using that session share a durable journal.
CLI and MCP return retained file paths in `evidence` for file journals.
[SQLite sessions](workspaces.md#session-evidence-storage) and the Python API
return opaque attempt IDs scoped to the task. Cancellation can leave a pending attempt whose outcome
must be investigated.

### Completion and cleanup

When journaling is enabled, failure to save a pending attempt prevents
dispatch. A known outcome is recorded before resource cleanup. If completion
fails, the caller keeps the operation result and receives a warning without
a completed evidence reference. Inspect the journal and application state before
retrying. Cleanup failures add a warning to the returned result without changing
its status or exit code. A completed journal entry can therefore predate a
cleanup warning. External cancellation during dispatch can leave a pending
attempt and does not authorize replay.

The session reserves a slot before starting a pending write. If the write
fails before publication, that slot is released. For the default file
journal, once a file name is visible,
the attempt counts even if its directory sync fails. Dispatch waits for both
file and directory synchronization, then checks cancellation and session
state again. A workspace deadline that expires during this wait reports
`not_sent`. A completion warning can also mean the completed file is visible
but its durability could not be confirmed. Inspect the attempt and the target
state before taking further action.

SQLite commits a pending transaction before the cancellation and session
checks that precede dispatch. It uses rollback journals and
`synchronous=EXTRA`. Each lock wait has a two-second budget. A blocked pending
write can return `EVIDENCE_BUSY` (exit 4, `not_sent`). The host never
automatically resubmits the operation. If completion cannot commit, inspect
the returned warning and the retained attempt. Only a matching pending
record can transition to completed. Competing finishers cannot overwrite
a committed result.

### Evidence pages

`read_evidence` keeps the existing `attempts`, `total`, `offset`, `limit`,
`session_id` and optional `oversized_attempts` fields. Records sort by start
time and then by attempt ID. Limits range from 1 to 100. Offsets past the
last record return an empty page. Concurrent insertions can shift offsets
between requests. SQLite reads the count and ordered page within one
transaction. Ordinary summaries use the index without loading full
payloads. Detail reads load the selected records. A summary over 16 KiB
is rebuilt from the selected record.

For files, each page scans the directory. The first page validates the manifest and records, then builds an in-memory
summary index. Later pages still verify scope and check each file's identity,
size and timestamps. New and changed files are decoded again. Ordinary
summaries reuse cached metadata. A summary larger than 16 KiB is reconstructed
only when selected. Detail pages read selected records and retain the existing
`record_not_inlined` behavior. Temporary files are ignored. An interrupted
refresh leaves the last complete index intact. Reopening rebuilds from the
same v1 journal files without a migration. Corruption still raises an error.
See the [measured I/O counts](runtime-benchmark.md#evidence-paging-comparison).

### Requested and effective input

Use `qa run show --run-dir <directory> --full` or MCP `read_evidence` with
`detail: true` to compare two redacted views of a journaled invocation.

- `requested_input` holds the caller's parsed parameters before defaults and
  type conversion. An empty object means no parameters were supplied.
- `input` holds the normalized parameters passed to the handler, including
  profile and operation defaults, before credentials are resolved. If an integer
  parameter defaults to 3, both `{}` and `{"quantity":"3"}` produce `quantity: 3`
  in this view.

The runtime applies the handler's input masking and recursive redaction to
both views. Browser fill values stay masked. A credential reference can appear
by name without its secret value. The pending record is durable before the
handler runs. A checkpoint has no execution parameters.

Session attempts rejected during admission or validation still count against
`maxOperations`. Their completed record has an empty `input` and an error with
`execution_outcome: not_sent`. Product CLI input validation failures do not
create a pending attempt. Earlier v1 journals without `requested_input` remain
readable. Their single `input` field is preserved as written and may contain
either caller parameters or resolved values. No second view is inferred.

### Journal byte limit and recovery

Each encoded manifest or record can contain up to 20,000,000 UTF-8 bytes, including formatting
and metadata after redaction. If the manifest or pending input exceeds this limit,
the command returns `EVIDENCE_INPUT_TOO_LARGE` (exit 2, `not_sent`) before dispatch.
The encoded operation ID may use at most one quarter of the budget because the
completion repeats it in the command and needs room for outcome metadata.

When a completed record exceeds the limit, the caller still receives the operation
result and a warning. The journal keeps the attempt and run IDs, correlation,
status, exit code, execution outcome and retry advice. The environment and error
code remain available unless either exceeds 16 KiB, in which case that value
becomes `[omitted]`. The record's `omitted: "result"` marks missing result and
diagnostic detail. If the summary with both inputs exceeds 128 KiB,
`omitted: "input_and_result"` marks both views as missing. The outer record's
`result` remains a completed envelope. A null
envelope on disk means the attempt is still pending.

`qa run show --run-dir <directory>` and MCP `read_evidence` list oversized files
from older journals separately under `oversized_attempts`. These IDs come only
from validated filenames. Their contents remain untouched and unverified. Counts
and page offsets cover readable attempts only. Keep the originals private and
check independent state for missing facts. Never repeat an operation to rebuild
evidence.

### Browser artifacts

Artifact metadata includes opaque ID, session ID, optional originating run ID,
media type, size, SHA-256, label, local file name, `private`, and `sanitized`.
Screenshots return metadata; MCP can additionally attach a bounded PNG content block.
Session traces are local sensitive archives and may lack a single originating run.
JSON redaction does not sanitize arbitrary pixels or trace archives.

Closed/expired sessions and stale targets return explicit errors. The session manager never silently
recreates browser state and repeats the previous action. Cleanup failures are warnings
and can make session closure partial without replacing earlier business observations.
