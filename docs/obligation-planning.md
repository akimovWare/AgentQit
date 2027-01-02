# Plan a direct check from required facts

The experimental planner accepts reviewed source excerpts and a task. A provider
proposes observable facts, selects read-only operations from a host-scoped
catalog and only then predicts each expected signal. The host compares the proposal with its independent
[prepared profile](prepared-cycle.md). Existing prepared and
[supervised](supervised-cycle.md) calls keep their behavior.

## Run the offline example

From a matching checkout, use a private state directory. The script uses a
deterministic provider, synthetic data and the actual SQLite cycle. It does
not require a model account, an MCP server or a running application.

```sh
uv run --frozen python -m examples.autonomous.obligations \
  --settings examples/autonomous/planning.json \
  --state .agentqit/planning.db --request-id expiry
```

An expired reservation must restore availability without consuming physical
stock. Look for three covered objectives, one advisory idea and two searches
for the third fact. The script declines unrelated inventory tools and asks
for `physical`. The resulting `stock.onhand` observation returns 8 where
the requirement calls for 11. The audited report shows FAIL. Repeating the command resumes the
[durable task](task-ledger.md) without a second planning attempt.

Copy the [example settings](../examples/autonomous/planning.json) to your
project. Set `max_replans` to zero and use a fresh request ID. The third
observation remains unresolved, `coverage.gaps` includes `NO_SELECTION`
and `report` is null. No reader runs on an incomplete proposal.

Try `search.mode` set to `auto` with the example budget and a fresh ID.
The entire read-only catalog fits in one selection prompt. The script
selects all three operations immediately, even with zero refinements.
The result and independent confirmation stay the same.

## Project settings

Pass a trusted JSON file to `ProjectPolicy.load(path)` in the host. Each
project can use separate files for different providers or models. Select
the provider separately in host code. Set every top-level and budget field explicitly. Unknown
keys, duplicate keys and implicit type conversions fail validation. The
sample numbers only configure the example. This file is independent of
the v1 workspace manifest and contains no credentials.

| Field | Meaning |
| --- | --- |
| `schema`, `project` | Use `qa.planning/v1` and the project's exact ID. |
| `search.mode` | `full` shares all allowed operations, `search` queries for each fact, `auto` attempts full and falls back to search if it cannot fit. |
| `search.catalog_token_budget` | Positive limit for the complete shared selection prompt. Ignored in forced search mode. |
| `search.max_candidates` | Positive cap on unique search hits per fact per round, across pages and phrases. |
| `search.backend` | `registry` uses existing AgentQit ranking and aliases. `fts5` uses SQLite's built-in BM25 in memory. |
| `search.page_size` | Candidates per page, from 1 to 100 under the registry contract. |
| `search.max_pages` | Positive page budget per phrase. Stop on a short page. |
| `search.max_queries` | Positive number of distinct initial phrases per fact. |
| `search.max_replans` | Additional selection rounds, including zero. Each unresolved fact can request one new phrase per round. |
| `model.max_calls` | Provider turns across drafting, selection, refinements and prediction, from 1 to 32. |
| `model.max_tokens` | Metered planning tokens, from 1 to 1,000,000. A call can exceed the remaining budget before the provider reports usage. |
| `model.timeout` | Seconds per model turn, from 1 to 180. |
| `max_reads`, `max_reviews`, `seconds` | Existing execution limits of 1–200 reads, 1–20 reviews and 1–86,400 seconds. Planning precedes this clock. |
| `require_regression` | Include additional proposed regression checks in the acceptance gate. Every approved profile objective stays mandatory under either setting. |
| `results` | Use one contract per operation or give every projected signal a unique name. |

### Choose a discovery mode

Full mode shares one sorted map of read-only IDs and purposes and one
schema enum across all required facts. It never opens a search index.
Search mode skips the full packet. Auto mode builds the full packet locally
and uses it when its estimated size is at most `catalog_token_budget`.
Over budget, or if a structured prompt field is too large, it opens the
configured search backend. Forced full mode stops with `CATALOG_BUDGET`
or `CONTEXT_LIMIT` instead. The plan stores the chosen `mode` and the
estimate in `full_catalog_tokens` (null if no full prompt could be built).

The estimate sums the instructions, redacted JSON data and output schema.
By default each UTF-8 byte counts as one unit, a conservative approximation
for byte-level tokenizers. To count with a local tokenizer, supply the same
deterministic `count_tokens(text) -> int` to `prepare` and `execute`. Each
nonempty part must produce a positive integer. Leave room for provider
overhead and the reply. The separate `model.max_tokens` limit applies to
actual reported usage over all planning calls. A complete plan normally
needs three calls plus any search refinements.

A large union of results can exceed the structured prompt size. Reduce the
page or query budget in that project's file if planning returns `CONTEXT_LIMIT`.
Increasing a search limit never expands access. The host must supply a
registry containing only metadata this model may see. Both adapters filter
mutations. The FTS5 index uses IDs, purposes and parameter names. It accepts
literal words and uses SQLite's default rank. If the SQLite build lacks
FTS5 the adapter stops with `FTS5_UNAVAILABLE`. It never changes engines
implicitly. The MCP server and its `search_operations` tool are unchanged.

### Define the signal the reader returns

For every supported observation supply the operation ID, a precise
description including units or boolean meaning and its type. Use
`boolean`, `integer` or `string` (a short identifier with an optional
list of distinct case-sensitive codes in `enum`). For example,

```json
{"operation":"stock.status","type":"string","description":"Current reservation status","enum":["ACTIVE","EXPIRED","CONSUMED"]}
```

These contracts describe the trusted reader's projected value. Keep
the approved answer in the independent profile. For example, `false`,
`0` and `"DENY"` have different meanings to the validator. A missing
contract or a prediction of `null` blocks admission. Undeclared keys,
missing predictions and values outside a declared type or enum invalidate
the reply. A malformed observation cannot count as a confirmed defect.
A contract alone grants no permission to read an operation.

If you used an earlier experimental draft of this planner, add the mode,
catalog budget, candidate cap and result contracts from the example.
Regenerate the proposal and use a fresh request ID.

### Check several signals from one operation

For a compound rule give **every** result a distinct `signal` equal to a
reader capability. The same operation can then serve separate objectives
under the same source. For example, a project can define these results.

```json
[
  {"operation":"stock.events","signal":"members","type":"string","description":"Ordered event IDs as ids_X_Y"},
  {"operation":"stock.events","signal":"totalElements","type":"integer","description":"Total matching event count"}
]
```

Pin two profile objectives, bindings and independent expected values before
planning. The reader projects by `ticket.binding.capability`. Each projection
gets its own evidence and may require a separate read. Keep the dataset stable
across reads. The planner sees signal names and descriptions without the
approved values. It assigns a matching signal or null to each proposed fact.
Additional ideas outside the approved source and capability pairs are advisory
even if labeled mandatory. Explicit regression policy still applies. An
omitted or downgraded objective leaves a gap. Correct page members cannot
cover an omitted or incorrect total. See the [offline scenario](../tests/lab/test_durable_tasks.py).

## Integrate with a host

Use [the warehouse host](../examples/autonomous/obligations.py) as an
example of the experimental Python interfaces. Prefer
[`run_task`](task-ledger.md) for durable intake and recovery. The lower-level
interfaces below allow a host to manage its own persistence.

1. Load a per-project policy and a reviewed feature snapshot. Pass a
   `SecretRedactor` with registered sensitive strings to both phases.
   Send only approved nonsecret text. The provider sees task and source
   excerpts, then each required fact and its candidate IDs and descriptions.
   A final turn receives the task, context and only the selected facts,
   cited rules and corresponding result contracts. The host keeps
   approved objectives and answers, the subject, reader inputs and
   operation definitions private.
2. Call `qa_autonomous.adapters.planning.prepare` with an existing
   `Provider`. Close the provider in a `finally` block. This phase can
   consume model quota. Persist the successful `ProposalRecord` privately.
   It contains predictions, decisions and metering. An interrupted planning
   attempt has no durable checkpoints. Never automatically retry it.
3. Use `execute` with that record, the same inputs, an independently
   approved profile, a reader, a reviewer and a journal. It replays
   decisions locally against the current catalog and policy. Each selection must
   reference an offered key for that fact or `NONE`. A repeated candidate
   set stops further retries for that fact. The read bindings and definition
   hashes remain under host control.
4. Inspect `Coverage` before using a cycle result. A missing mandatory
   fact, unapproved operation, conflicting prediction or omitted requirement
   blocks dispatch. Exploratory proposals and optional regression ideas
   remain visible as advisory items. They have no evidence or verdict.
   For a complete proposal the existing cycle performs its own reads,
   confirmation and review. A changed policy or recording requires a fresh
   request ID. Resume by calling `execute` with the saved record.

This path supports direct, scalar observations with one unambiguous binding
per source, operation and optional signal. Use the supervised cycle for factor tables. The
planner can propose facts from prose. A host still needs approved objectives
and independent expectations to authorize execution. Matching a source ID
and predicted value cannot establish that every clause of free text was
understood. Compare proposals with independent cases when evaluating a model.
