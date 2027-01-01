# Plugin API and compatibility

The distribution is `agentqit`; the CLI command is `qa`, and runtime imports use
`qa_runtime`. Product packages register in `qa_runtime.products` and return a
`ProductPlugin` with API version `qa.product/v1`.

A plugin can publish a validated [product map](product-knowledge.md) as a
`ProductGuide`. Existing plugins require no changes.

The supported extension surface is:

- `qa_runtime.ports.product`: plugin, guide, setup, components, prerequisites, and
  declared resource/auth dependencies.
- `qa_runtime.ports`: transport, handler, credentials, auth, and TLS protocols.
- `qa_runtime.models`: documented profile/operation/input/request/context models
  needed by those interfaces.
- `RuntimeFailure`, `ExitCode`, and the common result contract.
- The compiler/registry interfaces used by generated offline integration tests.

For a host managing a workspace and tasks, use the [Python embedding API](python-api.md)
under `qa_runtime.api`. CLI functions, MCP implementation classes, session storage
internals and underscore-prefixed methods remain private.

Plugin packages and the Orders example pin the runtime version that supplies `qa`.
Keep the dependency, schema snapshot, and integration tests aligned. Publish a
compatible dependency range only after testing it. The plugin API tag does not
extend compatibility guarantees to internal Python modules. See
[compatibility](compatibility.md).

Local workspaces need no installed product package. An optional workspace `product`
loads an installed plugin's composition, catalog, and guides; local header auth must
not conflict with that plugin. The shared application provides the browser handler
when browser settings are configured.

`ResourceBinding(section="none", config_field="")` declares a handler whose resources
are task-owned rather than selected from profile services/clusters. Its explicit auth
dependencies participate in onboarding. Unknown custom bindings do not gain
implicit access to new profile fields.

Standalone calls build and close their own runtimes. In a task session,
only [compatible built-in reads](workspaces.md#resource-lifetime-within-a-session)
share resources. The v1 plugin contract gives no concurrency guarantees for
custom handlers, auth or TLS. A custom runtime factory or `ProductPlugin`
subclass retains a per-operation lifetime, even for standard HTTP operations.
Factories should construct fresh mutable components on each call.

Kafka producers are cached per cluster only within their owning adapter.
Kafka calls keep per-operation runtimes, so session calls do not share
producers. Each consume or checkpoint creates and stops a separate consumer
to isolate assignments, offsets and other mutable state.

`InputRedactor.redact_input(plan, params)` can supply a safe input representation
for plans/journals without changing actual execution input. Browser fill masks plain
text values in these representations; credentials use references and lazy resolution.

For [exact HTTP inputs](workspaces.md#exact-http-request-decimals), the built-in
HTTP adapter writes `wire: number` fields as unquoted decimal tokens. An auth
provider that updates headers should retain the original `HttpRequest.json_body`
using `model_copy(update=...)`. Reconstructing it from `model_dump()` loses the
numeric marker. A custom HTTP port must support that encoding explicitly and
verify the resulting bytes before opting in.

For [non-JSON HTTP requests](workspaces.md#http-forms-files-and-raw-bodies),
preserve `HttpRequest.data` (form fields), `files` (wire names mapped to
`HttpFile` parts) and `content` (raw bytes). A multipart request can carry
both fields and files. JSON and raw bodies each exclude all other body
fields. Custom ports must encode these inputs explicitly. Let the multipart
encoder supply the boundary and matching header. Leave `Content-Type` unset
on clients used for forms or multipart requests. Avoid client defaults for
`Content-Length` and `Transfer-Encoding` for all three non-JSON encodings.
The HTTPX adapter rejects these conflicts before sending a request.

When targeting the [minimal installation](distribution.md#choose-dependencies-for-a-source-build),
declare the extras your plugin needs alongside its exact tested runtime pin.
For example, a plugin using Kafka with descriptor-set values can require
`agentqit[kafka,protobuf]==VERSION` after replacing `VERSION` with that pin.
A plugin supplying its own port owns the dependencies of that implementation.
Injecting a fake transport in offline compilation tests bypasses the default
driver. A selected Protobuf codec still requires its Python dependency.
Keep imports of optional SDKs inside product factories or transport-specific
modules so unrelated discovery remains usable.

Independent integration validation must install the built plugin with the runtime
in the same environment. A source-path import is useful during development but
does not prove that packaged catalogs, contracts, guides, and assets are complete.
