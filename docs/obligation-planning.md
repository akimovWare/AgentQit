# Plan a direct check from required facts

The experimental planner accepts reviewed source excerpts and a task. A provider
proposes one observation per fact and searches a host-scoped catalog before
seeing any results. The host compares the proposal with its independent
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
the requirement calls for 11. The audited report shows FAIL.

Copy the [example settings](../examples/autonomous/planning.json) to your
project. Set `max_replans` to zero and use a fresh request ID. The third
observation remains unresolved, `coverage.gaps` includes `NO_SELECTION`
and `report` is null. No reader runs on an incomplete proposal.

## Project settings

Pass a trusted JSON file to `ProjectPolicy.load(path)` in the host. Each
project can use separate files for different providers or models. Select
the provider separately in host code. All entries are required. Unknown
keys, duplicate keys and implicit type conversions fail validation. The
sample numbers only configure the example. This file is independent of
the v1 workspace manifest and contains no credentials.

| Field | Meaning |
| --- | --- |
| `schema`, `project` | Use `qa.planning/v1` and the project's exact ID. |
| `search.backend` | `registry` uses existing AgentQit ranking and aliases. `fts5` uses SQLite's built-in BM25 in memory. |
| `search.page_size` | Candidates per page, from 1 to 100 under the registry contract. |
| `search.max_pages` | Positive page budget per phrase. Stop on a short page. |
| `search.max_queries` | Positive number of distinct initial phrases per fact. |
| `search.max_replans` | Additional selection rounds, including zero. Each unresolved fact can request one new phrase per round. |
| `model.max_calls` | Provider turns across drafting, selection and refinements, from 1 to 32. |
| `model.max_tokens` | Metered planning tokens, from 1 to 1,000,000. A call can exceed the remaining budget before the provider reports usage. |
| `model.timeout` | Seconds per model turn, from 1 to 180. |
| `max_reads`, `max_reviews`, `seconds` | Existing execution limits of 1–200 reads, 1–20 reviews and 1–86,400 seconds. Planning precedes this clock. |
| `require_regression` | Include additional proposed regression checks in the acceptance gate. Every approved profile objective stays mandatory under either setting. |

A large union of results can exceed the structured prompt size. Reduce the
page or query budget in that project's file if planning returns `CONTEXT_LIMIT`.
Increasing a search limit never expands access. The host must supply a
registry containing only metadata this model may see. Both adapters filter
mutations. The FTS5 index uses IDs, purposes and parameter names. It accepts
literal words and uses SQLite's default rank. If the SQLite build lacks
FTS5 the adapter stops with `FTS5_UNAVAILABLE`. It never changes engines
implicitly. The MCP server and its `search_operations` tool are unchanged.

## Integrate with a host

Use [the warehouse host](../examples/autonomous/obligations.py) as an
example of the experimental Python interfaces.

1. Load a per-project policy and a reviewed feature snapshot. Pass a
   `SecretRedactor` with registered sensitive strings to both phases.
   Send only approved nonsecret text. The provider sees task and source
   excerpts, then each required fact and its candidate IDs and descriptions.
   The host keeps objectives, expected values, the subject, inputs and
   operation definitions private.
2. Call `qa_autonomous.adapters.planning.prepare` with an existing
   `Provider`. Close the provider in a `finally` block. This phase can
   consume model quota. Persist the successful `ProposalRecord` privately.
   It contains predictions, decisions and metering. An interrupted planning
   attempt has no durable checkpoints. Never automatically retry it.
3. Use `execute` with that record, the same inputs, an independently
   approved profile, a reader, a reviewer and a journal. It replays
   decisions locally against fresh search results. Each selection must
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
per source and operation. Use the supervised cycle for factor tables. The
planner can propose facts from prose. A host still needs approved objectives
and independent expectations to authorize execution. Matching a source ID
and predicted value cannot establish that every clause of free text was
understood. Compare proposals with independent cases when evaluating a model.
