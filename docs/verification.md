# Verification

Tests use fake transports, generated test certificates, and owned synthetic
loopback applications. Application-environment access and real credentials are
not required.

## Development checks

```sh
uv sync --frozen --extra browser
uv run ruff check src tests tools examples/orders/src
uv run ruff format --check src tests tools examples/orders/src
uv run pre-commit run --all-files
uv run python tools/check_public_content.py
uv run python tools/export_contracts.py --check
uv run qa browser install --headless-only
AGENTQIT_BROWSER_TESTS=1 uv run pytest
```

Browser tests require explicit provisioning. They cover context isolation,
stale and changed references, credential input, screenshots, traces, native
dialogs, and UI/API observations. Orders Lab supplies correct and deliberately
defective UI behavior. Business assertions belong to the acceptance tests.

The standard suite runs without browser binaries. CI runs it and the Chromium
acceptance tests on Linux with CPython 3.12, 3.13, and 3.14. To verify macOS
compatibility locally, use the development checks above.
Interface-payload and publication-content checks run separately.
See [GitHub Actions](https://github.com/akimovWare/AgentQit/actions/workflows/ci.yml)
for results on each commit. Windows is unsupported by the POSIX journal/artifact
implementation. Model reasoning and independent LLM evaluations are outside the
runtime test suite.

The standard suite also runs the [runtime and evidence benchmark](runtime-benchmark.md)
with synthetic transports. It checks the report schema, operation outcomes,
resource lifetimes and journal I/O counts without machine-specific latency limits.
Both journal implementations run the same [store tests](../tests/unit/test_evidence.py)
for pending records, restart, redaction, scoped reads, ordering and concurrency.
[SQLite tests](../tests/unit/test_sqlite_evidence.py) also interrupt a separate
process before commit, check database and sidecar permissions, and exercise
lock contention. Workspace tests cover cancellation and failed completion.

## Catalog search

The [offline discovery benchmark](interface-comparison.md#offline-retrieval-experiment)
needs no tokenizer download, model or service. The shared interface test covers
ranked and substring modes, filters, paging, admission and the legacy product
listing. CI checks the reviewed labels, exact baseline IDs and serialized sizes.

```sh
uv run pytest tests/integration/test_catalog_search.py tests/integration/test_mcp_server.py
```

## CLI compatibility

The [CLI baseline](../tests/fixtures/compatibility/cli-v1.json) was captured from
the installed CLI before the command groups moved. It records command paths,
argument names, option aliases including negative flags, and representative help.
The source suite checks it with Typer. The isolated installation check inspects
the installed command tree and runs the `qa` executable for each saved help page.
Both ignore terminal decoration and line wrapping. Review intentional changes
to this baseline alongside the corresponding command and user documentation.

```sh
uv run pytest tests/unit/test_cli_parsing.py tests/unit/test_dependency_boundaries.py \
  tests/integration/test_cli_evidence_workflow.py tests/integration/test_cli_workspace.py
```

The integration tests use fake transports for successful calls. They check
single-document JSON output, malformed input, repeated flags, input files,
mutation rejection, planning, invocation and saved run inspection.
The dependency tests scan imports inside functions as well as module-level
imports, reject cycles and enforce the runtime and CLI entry-point boundaries.

## Package checks

```sh
uv build
uv run python tools/verify_wheel.py dist
uv run python tools/verify_archives.py dist
uv run twine check --strict dist/*.whl dist/*.tar.gz
uv build examples/orders
```

Archive checks validate distribution identity, public dependency sources, source
content, and exclusion of operational files. Schema snapshots and a frozen v1
consumer workspace cover configuration/result compatibility. Release-gate tests
cover source/version/tag consistency and stale-archive rejection.

## Installed transport matrix

On Linux, the core CI jobs check that each supported Python version installs
the base package without optional SDKs. The CPython 3.12 job also runs
[the transport matrix](../tools/verify_transport_installs.py) through the
installed smoke check. Reproduce it from a clean checkout after `uv build`.

```sh
uv run python tools/verify_transport_installs.py --wheel dist/*.whl
```

It builds the Orders wheel separately and installs both artifacts into fresh
temporary environments for the base, each named extra, the combined backend
selection and `full`. Each probe uses isolated Python outside the checkout,
checks package membership and import origins, plans against a mixed catalog,
and reads a synthetic loopback endpoint through Python, CLI and MCP stdio.
Missing dependencies are checked before dispatch. Optional database, Kafka
and S3 plans stay offline. The browser probe imports Playwright without
launching or downloading a browser. Provisioned Chromium acceptance remains
a separate CI job. To constrain third-party versions for comparisons, pass
`--constraints` with the output of the following command.

```sh
uv export --frozen --no-dev --all-extras --no-emit-project --no-hashes -o /tmp/agentqit-pins.txt
```

## Installation size and startup

Run the measurement in each fresh wheel environment from outside the checkout.

```sh
/absolute/path/to/env/bin/python -I /absolute/path/to/AgentQit/tools/measure_install.py
```

A Linux CPython 3.12.16 run compared the revision immediately before the dependency split with the source
candidate using the same pinned dependencies and installed Orders wheel in both.
The baseline included all previous backend dependencies. Neither environment
included Playwright. Size sums unique files listed by installed distributions,
excluding bytecode. It excludes the interpreter, caches and browser binaries.
Startup is wall time for fresh subprocesses, one discarded warmup per command
and the median of five measured runs with warm filesystem caches.

| Measure | Before dependency split | Minimal source build |
| --- | ---: | ---: |
| Installed distributions including AgentQit and Orders | 58 | 44 |
| Listed package files | 87.02 MiB | 39.93 MiB |
| `qa --version` | 891 ms | 521 ms |
| `qa workspace plan items.list` | 920 ms | 643 ms |
| `agentqit-mcp --version` | 304 ms | 301 ms |

These local measurements describe startup and installed package files.
Host load and cache state affect timings. The version command does not
measure an MCP handshake. CI checks functionality without latency thresholds.
For operation and session costs see [the runtime benchmark](runtime-benchmark.md).

## Installed application

Use a fresh environment outside the checkout. Run `tools/smoke_installed.py` with
isolated Python (`-I`) and a new `--output` directory. It verifies package import
origins, version entry points, schema export, CLI JSON planning, MCP stdio and
the [Python API](python-api.md). The Python check discovers, describes and
plans an operation, opens a task, reads evidence and verifies task closure.
The smoke script reads the CLI baseline relative to its source location.
`--with-example` adds the independently installed offline Orders consumer,
a product CLI plan, a denied write and local journal inspection.
Adding `--browser` exercises UI creation, API observation, PNG capture and trace
finalization.

CLI parsing checks reuse the installed application; subprocess checks cover entry
points and stdio. Startup budgets and runtime execution deadlines are separate.
Synthetic records and artifact summaries remain in the output directory.

Provisioning uses public package/browser downloads. Configure trusted proxy/CA
settings through the relevant tool's supported options. Keep TLS verification
active. Local reports, trust material, credentials, journals, and caches remain
outside version control and distribution archives.

See [interface accounting](interface-comparison.md) and [release checks](releases.md).

The [blind Orders evaluation](orders-evaluation.md) checks scripted claims against task evidence in both builds.
