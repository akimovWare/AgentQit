# Architecture

AgentQit separates requirements and caller reasoning from deterministic execution.

```mermaid
flowchart TD
  CLI[Product CLI] --> Registry[OperationRegistry]
  CLI --> Compiler[CatalogCompiler]
  Agent[Workspace CLI, MCP and Python API] --> Workspace[WorkspaceApplication]
  Workspace --> Registry
  Workspace --> Compiler
  Workspace --> Sessions[SessionManager]
  Compiler --> Execution[Shared operation lifecycle]
  Sessions --> Execution
  Execution --> Runtime[QaRuntime]
  Execution --> Evidence[Optional evidence journal]
  Runtime --> Handlers[Operation handlers and ports]
```

| Component | Owns |
| --- | --- |
| `qa_runtime` | Contracts, compilation, execution, lifecycle, security, ports, adapters |
| `qa_cli` | Argument parsing, configuration selection, rendering, authoring commands |
| `qa_mcp` | Stdio tools, protocol rendering, and application lifecycle |
| Workspace | Profile references, local catalogs, auth composition, browser/session policy |
| Product plugin | Reusable catalog, optional composition, setup, guides and versioned product knowledge |
| `qa_autonomous` | QA planning, evidence requirements, reassessment, verdicts and reports |
| Session owner | Browser contexts, expiry, quotas, artifacts, task journal |
| Caller | Requirements, authorized scope, check selection, business conclusions |

## Reuse and dependency boundaries

A diagnostic client can import [`qa_runtime.api.AgentQit`](python-api.md)
(`qa.python/v1`) and use catalog discovery, planning and sessions independently
of the QA agent. CLI, MCP and Python operations share the `CommandResult`
envelope at schema version `1.0`. Operation success describes execution.
Only the caller decides whether the observations satisfy a requirement.

Product authors publish a [`ProductPlugin`](plugin-api.md) through
`qa_runtime.products` (`qa.product/v1`). The plugin can bind a
[product map](product-knowledge.md) to trusted local artifacts. The runtime
validates references without interpreting business rules. A QA host owns
the mapping from goals to checks, required observations and verdicts.
Its [provider contracts](autonomous.md) and `qa.report/v1` snapshots
require an exact runtime pin. See [migration rules](compatibility.md).

The [CI import checks](../tests/unit/test_dependency_boundaries.py) exclude
inward dependencies from the runtime to QA, CLI, MCP and concrete products.
MCP also stays independent of CLI and QA. An isolated Python process blocks
all three interface and agent imports while planning against a frozen workspace.

## Scoped product access

The [two-client example](scoped-orders.md) binds one host-issued grant to
each Python owner or MCP application. The runtime selects a private catalog,
checks operation and input permissions and restricts session resources.
The product validates the response and projects permitted fields before the
runtime completes the journal entry. QA evaluates the resulting observations
separately. Service authorization and filesystem isolation remain host duties.

## CLI command registration

`qa_cli.app:main` assembles the Typer tree. Registry, configuration, product,
authentication, run, workspace and browser groups own their command declarations.
Guide and invocation modules register the existing top-level commands. The MCP
launcher imports its server only when called.

Product and workspace commands use `qa_cli.inputs` for parameters, JSON files
and stdin. Product `qa plan` and `qa invoke` also accept checkpoint files through
`--after-cursor`. Product discovery uses
`qa_cli.selection` for the product, registry and profile scope. `qa_cli.guides`
builds task guidance and invocation templates. `qa_cli.execution` composes product
credentials and delegates plans, invocations and checkpoints to the shared
runtime. Command modules use `qa_cli.results` to render an envelope and propagate
its exit code. The command groups do not import the entry point.

## Execution

`CatalogCompiler` validates inputs, configuration, resource references, and bindings
synchronously without transport I/O or credential lookup. `QaRuntime` executes the
compiled operation through asynchronous handlers and ports. `aclose()` releases
owned resources.

Product selection and workspace policy stay with their respective adapters.
Both pass a compiled runtime to `qa_runtime.execution.execute_operation`.
Offline plans validate and mask input without dispatch. An invocation checks
admission and prepares input once. If a journal is attached, the runtime
records a pending attempt before dispatch and persists the returned outcome
before awaiting resource cleanup. Session ownership stays with the workspace.

Composition selects operation kinds before constructing built-in handlers.
`TransportFactory` imports each default adapter only when the corresponding
port is needed. An injected port bypasses its factory. Multiple selected
Kafka handlers share one port, and an injected port remains owned by the
build even if the operation does not use it. The catalog loads only codecs
referenced by selected operations. Product handlers cannot claim an unused
built-in kind. See [transport dependencies](distribution.md#choose-dependencies-for-a-source-build).

`SessionRuntimes` owns a detached runtime per compatible built-in read
operation in a task session. The application borrows a lease for execution
and evidence completion. Replacement stops new leases on the retired owner,
which closes after its last borrower returns. Calls without a session and
custom product factories retain single-use runtime ownership. See
[session resource lifetime](workspaces.md#resource-lifetime-within-a-session).

The `EvidenceStore` boundary covers initialization, pending and completed
writes, lookup by attempt ID, references, recovery and pages. The default
`RunStore` and the [opt-in SQLite adapter](workspaces.md#session-evidence-storage)
share record validation, redaction and compaction through `JournalCodec`.
A SQLite connection belongs to one worker call. Writes start with
`BEGIN IMMEDIATE`. Summary and detail commit together. A unique case and
attempt key prevents duplicates. The ordered index uses UTC start time
and attempt ID within the case. Async dispatch drains each journal worker
before returning its lease. The MCP evidence tool reads and renders a page in a worker thread.
The synchronous store API remains available to standalone inspection tools.

The engine is transport-neutral. Handlers compile typed requests and execute them
through adapters. Core imports neither CLI nor application-specific product code.
CLI discovers plugins through `qa_runtime.products`; a versioned `ProductPlugin`
provides its catalog and runtime components.

Ordinary integrations use local YAML workspaces. Independent product packages
supply reusable catalogs or custom auth/TLS/handler composition. Plugins execute
trusted Python code. See [the plugin API](plugin-api.md).

## Discovery

`OperationRegistry` runs shared discovery for the two CLIs, Python and MCP.
`qa_runtime.discovery` applies filters and ranks IDs and purposes locally.
Search returns bounded pages. The product CLI retains the full listing for
unpaged requests without search options. See [ranking, filters and retrieval
measurements](interface-comparison.md#discovery). Descriptions provide the chosen
operation's parameters and bindings. Catalog entries do not
become separate CLI commands or MCP tools. Search matches IDs and purposes.
See [CLI/MCP behavior](interface-comparison.md).

## Browser sessions and evidence

The MCP process or [Python host](python-api.md) owns browser contexts across actions. Each task has an explicit
session; references are scoped to its page and observation. Browser and backend
operations can append observations to the same journal. The CLI executes independent
backend operations; it does not attach to live browser contexts.

JSON redaction, browser artifact privacy, and workspace credential scope are
separate controls. Context isolation preserves task boundaries and does not undo
backend writes. See [browser behavior](browser-runtime.md) and [security](../SECURITY.md).

## Contracts

Profiles and catalogs use strict schemas and documented YAML aliases. Inputs have
typed validation and bounded resource bindings. CLI, MCP and Python hosts share `CommandResult`,
error codes, and uncertain-outcome semantics. Mutation admission precedes I/O;
credentials use explicit providers, recursive redaction, and validated TLS.

The caller compares observations with independently supplied requirements. A
transport response or action acknowledgment is not a business verdict. Unknown
write outcomes require state inspection before retrying.

[Compatibility](compatibility.md) defines the supported schemas and extension surface.
