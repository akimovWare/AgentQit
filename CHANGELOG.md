# Changelog

## Unreleased

- [Choose the next read](docs/adaptive-reads.md) from projected evidence,
  correct rejected choices and resume at a settled step. Compare a detail
  collection with a page and confirm differences within project budgets.

- [Assign work and read the local board](docs/work-host.md) with bounded
  reservations, fenced results and project event cursors. Build QA context
  from authorized facts while retaining a full independent audit.
  Existing work files require an [explicit upgrade](docs/task-ledger.md#upgrade-a-v1-work-database).

- [Accept tasks before planning](docs/task-ledger.md), replay decisions,
  track versioned cards and inspect legacy reports without modifying them.
  Check multiple [named signals](docs/obligation-planning.md#check-several-signals-from-one-operation)
  from the same operation against independent approved objectives.

- [Create an offline workspace](docs/project-onboarding.md) from local OpenAPI
  with `qa workspace onboard`. Review selected GETs, skipped declarations and
  response schema links. Both import paths now preserve signed int32 bounds.

- Try [per-fact planning](docs/obligation-planning.md) with explicit project
  budgets. Share a small catalog once or search with the registry or SQLite.
  Predict typed results after selection and verify coverage independently
  before the prepared QA cycle.

- Let a [QA supervisor](docs/supervised-cycle.md) choose direct observations
  or tables and prioritize pending checks. Record and replay decisions and
  run the two-domain offline exercise. Codex CLI integration is opt-in.

- Resume [prepared feature checks](docs/prepared-cycle.md) with a local
  SQLite journal, bounded reads, independent review and an immutable
  JSON and Markdown report. Try three offline Orders cases from a checkout.

- Give [support and QA](docs/scoped-orders.md) separate access to a single
  order through Python and MCP. Validate response identity and select
  allowed fields before publishing results or completing journal entries.
  Review cancellation against API, UI and inventory evidence in QA.

- Label [observatory demos](docs/autonomous.md#which-goals-can-run) in plans,
  status and reports. Unsupported goals stop before provider or state access.
  See the [upgrade notes](docs/compatibility.md#observatory-demo-after-031).
- Load a [versioned product map](docs/product-knowledge.md) from the Orders
  plugin and check references against its local sources and catalog.
- Compare [scripted Orders trials](docs/orders-evaluation.md) against a
  recorded baseline and exercise missing, stale and unrelated evidence.

## 0.3.1 - 2026-12-30

- Use [compact reasons](docs/stage-decisions.md#compact-reasons) to propose
  completion, a return, a limitation or an omission. Typed returns check
  the cited fact or question when deciding and replaying a turn.
- Store [stage decisions](docs/stage-decisions.md#store-one-decision-per-journal-entry)
  directly with `StageEvent.payload()`. Restore each event with
  `StageEvent.from_payload(payload, order=position)` at its host journal position.

## 0.3.0 - 2026-12-29

- Try [`qa auto`](docs/autonomous.md) offline. Pause and resume a synthetic
  run, inspect its status or cancel it, and read the evidence in JSON or
  Markdown. The built-in providers are deterministic. For your own system,
  supply a host and providers through the Python SDK.
- Link checks with [prerequisites](docs/autonomous.md#require-one-check-to-pass-before-another).
  A dependent read waits for a fresh pass. Invalid graphs and duplicate
  plan keys are rejected before execution.
- Turn a local feature description into a decision table with
  [`qa auto design`](docs/feature-design.md). Inspect coverage and gaps
  before execution. Hosts can verify step catalogs and resolve missing
  reads from pinned OpenAPI contracts.
- Continue independent checks when a [source is unavailable](docs/partial-sources.md).
  Preserve verified observations across restarts and revisit only disputed
  checks after [independent review](docs/qa-workflow.md).
- Use [`qa_autonomous.sdk.stages`](docs/stage-decisions.md) to reconstruct
  state with `project()`, record planning decisions with `state.plan()` and
  select the next step with `state.advance()`. The host verifies evidence,
  authorizes work, executes it and saves events in order.
- Set [`retryUnauthorized: false`](docs/compatibility.md#optional-autonomous-checks-and-single-attempt-reads)
  on an HTTP service to stop after the first 401. Existing retry behavior
  remains the default.
- Replay a [cancellation in Orders Lab](examples/orders/README.md#review-a-cancellation-offline)
  to see how late UI evidence changes a verdict without repeating the write.
  Example files ship in the source distribution and checkout.

## 0.2.0 - 2026-12-23

- Keep evidence journals readable after oversized results. Report omitted detail,
  reject oversized pending input before dispatch, and identify older oversized
  files separately from readable attempts.
- Preserve run ID, trace context and environment in workspace timeout results
  and completed journal entries.
- Record requested and effective inputs in CLI and session journals, validate
  each invocation once and apply handler masking to product CLI plans.
- Support [form, multipart and raw HTTP bodies](docs/workspaces.md#http-forms-files-and-raw-bodies)
  with bounded inline payloads and explicit local file uploads through
  `--upload` on product and workspace CLI plans and invocations.
- Support optional exact decimal strings in HTTP body parameters with declared
  precision, scale and JSON number or string encoding.
- Add an offline benchmark for runtime setup, HTTP client and database pool
  lifetimes, and the cost of reading and writing session evidence.
- Share operation execution and discovery across product CLI, workspace CLI
  and MCP. Persist known outcomes before cleanup and preserve them with
  warnings if evidence completion or cleanup fails.
- Reuse compiled plans, HTTP clients and database pools for compatible reads
  in one task session. Retire stale owners on configuration or identity changes
  and drain active leases before shutdown.
- Index evidence summaries in memory and refresh changed records across
  processes. Move journal work off the event loop and check cancellation
  before dispatching a durably recorded operation.
- Add the async `qa.python/v1` embedding API with managed workspace and
  task sessions, typed discovery, planning, execution and evidence retrieval.
  Include an offline Orders consumer in the example plugin wheel.
- Split CLI registration, input handling, guides and command groups into
  focused modules. Check command paths, flags and help against an installed
  CLI baseline.
- Install a smaller default dependency set. AgentQit loads only selected
  transports. Choose `[postgres,kafka,s3,protobuf]`
  for all previous backend SDKs or `[full]` to include Playwright. See
  [upgrade guidance](docs/distribution.md). Browser binaries remain separate.
- Offer [SQLite evidence](docs/workspaces.md#session-evidence-storage) for new
  sessions. Preserve default file storage, inspect either format with
  `qa run show`, and compare both stores in the offline benchmark.
- Share [ranked discovery and filters](docs/interface-comparison.md#discovery)
  across CLI, Python and MCP. Product CLI searches support bounded pages.
  Plain and filter-only product listings remain complete. Substring mode
  preserves literal matching and ID order. Unknown HTTP service filters now
  return `INVALID_SERVICE_FILTER`.
- Add offline Orders Lab evaluation tools for comparing agent outcomes,
  recorded evidence, time and shared budgets.

## 0.1.3 - 2026-11-24

- Add an opt-in profile setting for exact decimal values in HTTP JSON responses.

## 0.1.2 - 2026-11-22

- Accept PostgreSQL DSNs with multiple hosts and per-host ports. Asyncpg can
  select a writable server with `target_session_attrs=read-write`.
- Report an unavailable database when no host satisfies `target_session_attrs`.

## 0.1.1 - 2026-11-11

- Fix Vault credential-source construction for workspace CLI and MCP operations.
  Offline plans remain credential-free; execution honors the application's
  explicitly supplied credential environment.

## 0.1.0 - 2026-11-02

- CPython 3.12, 3.13, and 3.14 support on macOS and Linux.
- Product-neutral runtime and CLI with public dependency sources.
- Local YAML workspaces and independently installed product plugins.
- Local stdio MCP with bounded discovery, plans, observations, invocation, and checkpoints.
- Interactive Playwright task sessions, scoped snapshot references, typed actions,
  input masking, approved credential refs, screenshots, and private traces.
- Shared UI/backend journals, expiry/session/operation limits, and uncertain-outcome handling.
- Explicit environment credentials and standard Bearer/API-key header composition.
- Synthetic Orders UI/API, a separate plugin distribution, and deliberate frontend fault acceptance.
- Agent/contributor guides, CI, archive inspection, and isolated install checks.
- Workspace-aware MCP discovery: backend task/evidence tools remain available;
  browser-only tools appear only when browser capabilities are configured.
- Installed-version commands, workspace schema export, frozen v1 consumer checks,
  reviewed schema snapshots, and a documented compatibility/upgrade policy.
- Reproducible CLI/MCP context accounting against synthetic local backend workflows.
- Manual release preparation, source/tag/version checks, retained artifact hashes,
  strict package metadata validation, and protected Trusted Publishing.
