# Local workspaces

A workspace connects an ordinary backend without building or installing a Python
product package. Packaged plugins remain available for reusable integrations and
custom composition. Both paths use the existing compiler and runtime.

For a project with OpenAPI, [generate a GET-only workspace](project-onboarding.md)
from the local contract with `qa workspace onboard`.

## First local checks

With AgentQit installed (see [distribution](distribution.md)):

```sh
qa workspace init --directory ./sample-qa --name sample
qa workspace list --workspace ./sample-qa
qa workspace list --workspace ./sample-qa --query items --kind http --service api --read-only --limit 5
qa workspace describe items.list --workspace ./sample-qa
qa workspace doctor items.list --workspace ./sample-qa
qa workspace plan items.list --workspace ./sample-qa
```

For source development, run `uv sync --frozen` in the checkout and
prefix these commands with `uv run`. A source checkout is a development workflow,
not a requirement for an installed application.

These commands use a reserved `.invalid` address and perform no backend calls.
`init` requires a new directory. Replace the sample declaration and profile with
reviewed contracts and an authorized QA target before invoking anything.

`agentqit.yaml` references local files:

```yaml
apiVersion: agentqit/v1
name: sample
profile: profile.yaml
registry: [operations]
limits:
  operationTimeoutSeconds: 60
```

References must stay within the workspace directory, including resolved symlinks.
The profile must be a `.yaml` file. Multiple registry files/directories are allowed.
An optional `product` selects an installed plugin for special composition; local
`auth` must not conflict with its providers.

`init` creates `profile.yaml`. You can rename it to `qa.yaml` and set
`profile: qa.yaml` in `agentqit.yaml`; the filename is not fixed. Keep the workspace
outside the installed tool environment so application upgrades do not replace it.

## Parameter defaults and evidence

For an omitted parameter, the runtime checks profile `defaults` before using
the operation's declared default. Planning and invocation normalize values to
the declared type. Session journals retain the redacted caller request and
the effective handler input. See [input evidence](result-contract.md#requested-and-effective-input).

## HTTP forms, files and raw bodies

The HTTP handler defaults to JSON. Set `config.bodyKind` in the operation
catalog to select another encoding. The [example workspace](../examples/http-bodies/operations.yaml)
declares all three alternatives.

| `bodyKind` | Parameter locations for the body | Encoding |
| --- | --- | --- |
| `json` | `body`, `credential-body` | Existing JSON object or root parameter |
| `form` | At least one required `form` field | `application/x-www-form-urlencoded` |
| `multipart` | At least one required `file`, optional additional files and `form` fields | `multipart/form-data` with an automatically generated boundary |
| `raw` | Exactly one required `raw` parameter | The decoded bytes, including an empty payload |

For example, declare an upload with a file called `attachment` on the wire.

```yaml
- id: documents.upload
  purpose: Upload a document with a caption.
  mutating: true
  parameters:
    document: {location: file, type: object, name: attachment, required: true}
    caption: {location: form, type: string, name: title}
  config: {service: documents, method: POST, path: /documents, bodyKind: multipart}
```

Try either plan from the repository root. Both use synthetic data and perform
no network calls. The second reads a local file selected on the command line.

```sh
qa workspace plan documents.upload --workspace examples/http-bodies \
  --input-file examples/http-bodies/input.json
qa workspace plan documents.upload --workspace examples/http-bodies \
  --upload document=examples/http-bodies/input.json --param 'caption=Sample'
```

Product and workspace `plan` and `invoke` accept `--upload KEY=PATH` once per
`file` or `raw` parameter. A multipart upload sends the basename. Each file uses
`application/octet-stream`. For a different media type, use inline JSON.
Keep the input file and uploaded file separate when combining these options.
Only use `invoke` against an authorized target. For a write, supply
`--allow-mutation` with environment `qa`. MCP additionally requires the
host's mutation capability.

Use the same JSON object for `--input-file`, MCP `inputs` and Python parameters.
For example, the following sends four bytes as the attachment.

```json
{
  "document": {"filename": "sample.bin", "encoding": "base64", "data": "AP9hYg=="},
  "caption": "Example document"
}
```

- Declare `file` and `raw` parameters as objects without catalog defaults
  or nested `properties`. The handler validates the payload directly to
  preserve case-sensitive encoded data.
  Each object requires `encoding` (`utf8` or standard padded `base64`) and
  string `data`. Optional `contentType` accepts a media type such as `image/png`
  without parameters. Only a file requires and accepts `filename`, a simple
  basename. JSON inputs and catalogs cannot select a host path.
- A raw input for `documents.replace` can be
  `{"id":"example","payload":{"encoding":"utf8","data":"hello","contentType":"text/plain"}}`.
  Files and raw bodies are buffered in memory. The combined decoded limit
  is 5 MiB per operation. The CLI JSON input document retains its separate
  1,000,000-character limit. Use `--upload` for larger local files.
- Form fields accept strings, integers, numbers and booleans. The handler sends
  normalized text, using `true` and `false` for booleans. Use distinct wire
  names. Keep `fixedBody`, `bodyRootParameter` and exact decimal bindings
  on JSON operations. For other encodings, leave `Content-Type`,
  `Content-Length` and `Transfer-Encoding` to the handler and transport.
- Plans and both journal input views mask the entire declared file or raw
  parameter as `***`. Ordinary form fields and server responses follow the
  usual redaction rules. A service may echo uploaded bytes. Use nonsecret
  fixtures and restrict response fields when appropriate.

## Exact HTTP request decimals

For a top-level HTTP JSON body parameter, add a `decimal` block to `type: number`.
This [offline quote workspace](../examples/decimal-input/operations.yaml) uses
both JSON encodings. Its amount declaration is equivalent to the following YAML.

```yaml
amount:
  type: number
  location: body
  required: true
  decimal:
    precision: 18
    scale: 9
    wire: number
```

Supply fixed-point **strings** in JSON, MCP `inputs`, and YAML defaults. The
shell quotes below keep the inner JSON quotes intact. Both commands plan the
same operation offline from the repository root.

```sh
qa workspace plan quotes.create --workspace examples/decimal-input \
  --param 'amount="123456789.123456789"' --param 'rate="0.000000000000000010"'
qa workspace plan quotes.create --workspace examples/decimal-input \
  --input-file examples/decimal-input/input.json
```

The [input file](../examples/decimal-input/input.json) also works as the JSON
object for product CLI `--input-json` or MCP `inputs`. Plans and evidence keep
the validated strings, including trailing zeros. With `wire: number` on
`amount` and `wire: string` on `rate`, the HTTP body has these exact bytes.

```json
{"amount":123456789.123456789,"rate":"0.000000000000000010"}
```

- `precision` ranges from 1 to 100. `scale` ranges from 0 to `precision`.
  At most `precision - scale` whole digits and `scale` fractional digits fit.
  The leading zero before a fraction and the minus sign use no precision.
  Fractional trailing zeros count. Overflow fails before dispatch, without rounding.
- Use ASCII digits, an optional minus sign and an optional decimal point with
  digits on both sides. Omit redundant leading zeros. Exponents, non-finite
  values, explicit nulls and unquoted JSON numbers are rejected. A client that
  already rounded a value must obtain the original digits before sending it.
- Optional inclusive bounds are quoted strings inside `decimal`, for example
  `minimum: "-1.000"` and `maximum: "1.000"`. Ordinary numeric bounds cannot
  be mixed with exact ones. `lessThan` requires two exact parameters.
- The built-in HTTP adapter supports a named JSON field or a scalar
  `bodyRootParameter`. Nested fields, array items, headers, query/path values,
  credential body parameters and other transports do not accept this option.

## Exact HTTP response decimals

Set `httpResponseDecimals: true` at the top level of a profile to read fractional
and exponent-form JSON numbers in every standard HTTP response as `Decimal`.
CLI JSON, MCP results and saved evidence represent these values as exact decimal
strings. JSON integers remain integers. Profiles without this setting retain
the existing floating-point behavior.

## Explicit environment credentials

The profile stores variable names and references, not secret values:

```yaml
environment: unconfigured
services:
  api:
    baseUrl: https://api.example.invalid
    authRef: api-token
credentials:
  provider: env
  bindings:
    sample/api-token: SAMPLE_API_TOKEN
```

Add the auth provider to `agentqit.yaml`:

```yaml
auth:
  api-token:
    kind: bearer
    credentialRef: sample/api-token
```

For an API-key header, use `kind: api-key` and `headerName: X-API-Key`.
Supply the environment value through your approved secret-management workflow;
never put it in a command argument or tracked file. Values are retrieved only
during execution and registered for redaction. Missing mappings/values fail closed.
An environment source never falls back to Vault or a helper.

Vault profiles remain supported with their explicit provider configuration.
`doctor` and `plan` validate locally without retrieving credentials.

## PostgreSQL connections

Use a single host (including a DNS alias or load balancer) or a comma-separated
list of hosts in `databases.<name>.dsn`. Each host can specify its own port.
Keep database credentials in the configured credential source:

```yaml
databases:
  orders:
    dsn: postgresql://db-a.example.invalid:5432,db-b.example.invalid:5433/orders?target_session_attrs=read-write
    usernameRef: orders/db/username
    passwordRef: orders/db/password
```

With `target_session_attrs=read-write`, asyncpg selects a server that accepts
writes when it opens a connection. Without that option, normal driver defaults
apply. A DNS alias can route to the writer if the balancer is configured for it
and its hostname passes TLS verification. `targetServerType` is a JDBC option.

## MCP

Launch the local server using the installed application:

```sh
agentqit-mcp --workspace /absolute/path/to/sample-qa
```

Configure the MCP host to launch that executable with those arguments. It speaks
stdio and keeps protocol stdout clean. An equivalent command is
`qa mcp --workspace /absolute/path/to/sample-qa`. If the host does not inherit your
shell's `PATH`, configure the absolute path to the installed executable. For source
development, use the checkout's `.venv/bin/agentqit-mcp` instead.

Tools provide bounded search, operation descriptions, offline plans, a read-only
observation entry point, and explicit invocation. All return the
[common result envelope](result-contract.md); protocol errors mark failed commands
as MCP tool errors as well. A successful observation is not a business verdict.

Mutation is closed by default. An explicitly authorized operator must enable the
server's `--allow-mutation` capability; the call must also opt in, and the profile
must have exact `environment: qa`. A tool argument alone cannot grant permission.
For CLI workspace invocation, the operator's explicit flag supplies that capability.

The overall workspace execution budget covers authorization and transport I/O.
An uncertain write timeout returns `execution_outcome: unknown` with
`retry_advice: read_state_first`. Cleanup problems are warnings and do not erase a
known operation result.

## Session evidence storage

By default every MCP or Python task session has a file journal. To use SQLite
for new sessions, add the following selection to `agentqit.yaml`. If you
already have a `sessions` section, keep the existing limits in that section.

```yaml
sessions:
  evidenceBackend: sqlite
```

The accepted values are `file` and `sqlite`. Restart the host after editing
the manifest. Each session has its own private journal directory under
`.agentqit/runs/<session_id>/journal`. SQLite uses the standard Python
driver and a local `evidence.sqlite3` file. Use a local filesystem with
reliable locking, atomic writes and synchronization. Keep the workspace
private to the current OS user. Directory and database modes are 0700 and
0600. Browser artifacts remain separate, under the same session owner.

The setting leaves all existing journals in place. It does not change
product CLI `--run-dir` writes or add a journal to one-shot workspace CLI
calls. Use MCP `read_evidence` or Python `session.evidence()` during the
task. A SQLite attempt ID belongs to its session. To inspect a closed
journal locally, set `JOURNAL` to the exact retained journal directory
and run the following commands in a private terminal.

```sh
qa run show --run-dir "$JOURNAL"
qa run show --run-dir "$JOURNAL" --full
```

These commands recognize the stored format and do not resume a session.
They can display large, sensitive inputs and observations. SQLite can
recover an interrupted transaction on open. A pending record calls for
an independent check of application state before considering a retry.

For the [measured trade-offs](runtime-benchmark.md#sqlite-comparison),
compare your workload on the target filesystem before changing the default.
See [backup and rollback](compatibility.md#session-journal-backup-and-rollback)
and [evidence semantics](result-contract.md#browser-and-task-evidence).

## Resource lifetime within a session

Repeated reads of the same compatible operation in one task session share a
compiled plan and its HTTP client or PostgreSQL pool. The first use composes
the runtime once, including when callers arrive together. Each invocation
gets a separate run ID, trace, input validation and journal attempt. HTTP
cookies can persist between those reads. Separate sessions have independent
credential sources, clients, cookies, pools and redactors.

Reuse applies to built-in read-only HTTP GET, HEAD and OPTIONS operations
without caller-supplied headers or credential-body fields, and built-in
read-only database queries without custom column decoders. Credentials can
come from the declared environment bindings. Vault, custom composition,
injected ports, writes, browser handlers and other operations keep their
per-call runtimes. Offline plans and doctor checks never open a client or pool.

The owner checks the loaded profile, selected operation, auth configuration
and previously used environment credentials before reuse. A changed value
retires the previous owner. A change during setup can return
`SESSION_CONFIGURATION_CHANGED` before dispatch. Review the new operation
before invoking it. File edits require a workspace reload. For a different
task or identity, start a new session to keep journals and cookies separate.

Explicit close returns `SESSION_BUSY` during active work. Expiry and shutdown
stop new calls and wait for active leases to finish before closing resources.
Cancelling a call retires its shared runtime. Cleanup warnings are available
on session close. No resource replacement automatically repeats an operation.
See the [runtime benchmark](runtime-benchmark.md) for measured costs.

## MCP discovery size

Workspace CLI, MCP and Python use the same [ranked search and filters](interface-comparison.md#discovery).
Use `--mode substring` for literal matching. Inspect the selected ID with
`qa workspace describe` and verify its contract before execution.

A backend workspace advertises 10 tools: six catalog/execution tools and four task/
evidence tools. Configuring `browser` adds `observe_page`, `browser_action`, and
`screenshot`, for 13 tools in total. The set is fixed when the process starts;
restart it after changing capabilities. Browser sessions require the browser extra
and explicitly provisioned binaries as well as workspace configuration.

Operation declarations are catalog data, not separate MCP tools. The agent searches
bounded metadata and requests a selected operation's description before planning
and execution. Adding catalog operations does not grow the tool definitions.
See [interface comparison](interface-comparison.md) for measured payloads and host limits.
