# CLI and MCP

CLI and local stdio MCP use the same compiler, execution core, and result contract.
CLI supports terminal agents, setup, diagnostics, backend invocation, and CI.
MCP provides structured tools and persistent interactive browser sessions.

## Discovery

A backend workspace exposes 10 MCP tools. Browser configuration adds three,
for 13 total. Adding catalog operations does not add tools or CLI commands.
Use search to find candidates. Inspect their typed descriptions, then plan
the selected operation before executing it by its exact ID.

### Equivalent searches

Search runs locally without credentials, transport calls or a model endpoint.
The two commands below give equivalent pages when both use the Orders
catalog. The product CLI requires the example plugin.

```sh
qa registry list --product orders --search 'list orders' --kind http --service orders --read-only --limit 5
qa workspace list --workspace ./examples/orders --query 'list orders' --kind http --service orders --read-only --limit 5
```

In Python use `await client.search("list orders", kinds=["http"], services=["orders"], mutating=False, limit=5)`.
The MCP `search_operations` tool accepts the following arguments.

```json
{"query":"list orders","kinds":["http"],"services":["orders"],"mutating":false,"limit":5}
```

| Option | CLI | Python and MCP |
| --- | --- | --- |
| Query | Product `--search`, workspace `--query` | `query` |
| Ranking | `--mode ranked` or `--mode substring` | `mode` |
| Page | `--limit`, `--offset` | `limit`, `offset` |
| Handler kinds | Repeat `--kind` | `kinds` list |
| HTTP services | Repeat `--service` | `services` list |
| Admission labels | Repeat `--admission` | `admissions` list |
| Mutation flag | `--mutating` or `--read-only` | `mutating` boolean |

A query can contain up to 256 characters. A page defaults to 20 operations,
accepts a limit of 1–100 and starts at a nonnegative offset, zero by default.
Results contain `operations`, `total`, `limit` and `offset`. Counts reflect
all matches before paging. A miss or offset past the end returns an empty
list. The product CLI also includes `requiredParameters` and `optionalParameters`
in each entry.

For compatibility, plain `qa registry list` and product lists with only
filters still return the full `operations` list without page metadata.
Specifying `--search`, `--mode`, `--limit` or `--offset` requests a page.
Use `--search ''` for the same first page as an empty workspace search.
Product descriptions include invocation templates and guides. They preserve
typed fields with sensitive names and mask their defaults. Workspace
descriptions apply recursive redaction to the complete response, which can
hide a sensitive field's entire definition.

### Filters and ranking

Filters combine with AND. Values in the same list combine with OR. An omitted
or empty list imposes no restriction. Values are trimmed. Kinds and admission
labels ignore case. Kinds must exist in this catalog. Services select only
HTTP operations and must match a declared `config.service` key exactly,
including case. `api` and `API` can refer to different resources. Supported
admissions are `prototype`, `diagnostic`, `agent-read`, `agent-mutate` and
`expert-only`. Unknown or blank values fail with `INVALID_KIND_FILTER`,
`INVALID_SERVICE_FILTER` or `INVALID_ADMISSION_FILTER`. Valid filters can
still have an empty intersection.

The default `ranked` mode applies Unicode NFKC normalization, case folding
and whitespace folding. It matches only IDs and purposes. The ranking tiers
are ordered as follows.

1. Exact ID.
2. Exact purpose.
3. Every query word appears in the combined ID and purpose, in any order.
4. All words match after expansion through a small
   [reviewable vocabulary](../src/qa_runtime/discovery.py). It includes
   singulars, plurals and selected English, Russian and Spanish equivalents.
   For example, `void order` and `отменить заказ` can both find `orders.cancel`.
5. Literal substring in the normalized ID or purpose.

A query equal to a known ID uses only exact and substring tiers. Word matching
splits on punctuation, underscores and whitespace. It ignores repeated words
and common English and Spanish articles. Within a tier prefer more query
concepts in the ID, then fewer unrelated ID concepts, then the original ID
in ascending order. An empty or whitespace-only query uses ascending ID order.
The `substring` mode reproduces the earlier algorithm. It trims outer query
whitespace, case-folds, checks for a literal substring in ID or purpose and
sorts by ID. It does not normalize inner spaces or expand synonyms.

Ranking and `admission` are discovery metadata. Neither grants execution
permission or changes any mutation check. A matching result can still be
irrelevant to the task. Verify the contract before acting.

### Offline retrieval experiment

```sh
uv run python tools/benchmark_search.py --output .agentqit/search-report.json
```

Choose a new output file. The [reviewed fixture](../tests/fixtures/discovery/relevance.json)
lists the intent and relevant IDs for each query. It combines 14 direct
operations with 500 distractors from ten related diagnostic and audit
families, each repeated across 50 regions. Both algorithms ran on the same
514 operations. All 24 substring pages matched the pre-change registry
at tree `0ced56a5`.

| Metric | Substring | Ranked |
| --- | ---: | ---: |
| Macro recall@5 across 23 positive queries | 21.74% | 86.96% |
| Incorrect first result | 4 | 0 |
| Positive queries with no result | 14 | 3 |
| Irrelevant results across the first five positions | 20 | 37 |
| Compact JSON bytes across all 24 pages | 4,906 | 9,455 |

Recall is the share of relevant IDs in the first five results, averaged
equally across queries with relevant IDs. The negative query was empty in
both modes. A wrong first selection counts a nonempty page headed by an
irrelevant ID. No agent chooses or executes an operation during this test.
Sizes measure compact UTF-8 JSON for the workspace page, excluding the command
envelope, product parameter lists, protocol framing and duplicate content.

Ranked search answered more queries and returned more irrelevant alternatives,
increasing payload size. Smaller limits and filters can narrow the result.
The three unanswered requests were `return payment`, `arrange reimbursement`
and `annuler la commande`. The vocabulary covers selected terms and
languages only. Regional repetition and curated queries make this a stress
fixture. Independent catalogs and user queries would be needed to assess
generalization or justify a heavier retrieval method.

## Operation lifecycle

All interfaces share input preparation, dispatch, evidence completion and
cleanup. Offline plans show the same normalized, masked input. Product plans
also include the selected scope, transport config, contract and safety hints.

| Capability | Product CLI | Workspace CLI | MCP |
| --- | --- | --- | --- |
| Discovery | Registry list and describe | Paged list and describe | Paged search and describe |
| Offline checks | Plan and doctor | Plan and doctor | Plan |
| Checkpoint | `qa checkpoint` | No standalone command | `checkpoint_operation` |
| Journal | Optional `--run-dir` | One-shot, no journal | Optional task session |
| Browser ownership | None | None | Explicit browser session |
| Mutation opt-in | `--allow-mutation` | `--allow-mutation` | Host grant and caller opt-in |

Writes also require the exact environment `qa`. The MCP read-only tool rejects
mutations independently of host capability. Workspace calls honor the manifest
deadline and remaining session lifetime. Product CLI calls use handler timeouts.
See [result and evidence semantics](result-contract.md) for rejected attempts,
unknown outcomes and cleanup warnings.

## Context use

CLI help and command results enter the agent's context as requested. An MCP host
can expose tool definitions eagerly or use its own discovery mechanism. The host
also controls how text and structured results are presented to the model.

Keep search results and observations bounded in either interface. Request details
selectively. Schema size, output duplication, command paths, images, and host
instructions all affect context use; interface choice depends on the client and task.

## Payload benchmark

```sh
uv sync --frozen
uv run python tools/benchmark_interfaces.py --output .agentqit/context-review
```

Use a new output directory. The command starts a synthetic Orders backend on
loopback, verifies CLI/MCP outcomes, and writes summaries, transcripts, and retained
records. The reference tokenizer is `o200k_base`; its vocabulary is cached after
the first download.

Workflows cover discovery/read, invalid UUID rejection, write admission, and
creation/read/cancellation. An expanded catalog checks that adding 500 operations
leaves MCP definitions unchanged. Browser schemas are counted without launching
a browser.

| Metric | Included |
| --- | --- |
| CLI interaction | Serialized command arguments and actual JSON stdout |
| MCP interaction | Tool name/arguments and text results |
| Cold CLI | Interaction plus root, workspace, and invoke help |
| Cold eager MCP | Interaction plus all tool definitions and server instructions once |
| `used_definition_tokens` | Definitions of tools used in the workflow |
| Structured duplication | Additional payload if a host includes both text and `structuredContent` |

CLI calls use Typer's test runner; MCP calls use the SDK's in-memory transport.
Installed-process checks are described in [verification](verification.md).
The accounting excludes host prompts, reasoning, image tokens, billing, process
latency, and independent model performance. `used_definition_tokens` excludes
host discovery overhead and is not a deferred-client measurement.

CI runs the workflows and retains the summary for each revision. Timing, paths,
identifiers, serialization, and dependencies affect the values between runs.
