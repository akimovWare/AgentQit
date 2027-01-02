# Connect a project from OpenAPI

Create a local workspace that a diagnostic client, a QA host or an MCP host
can inspect. The authoring step reads local files and compiles HTTP operations
without importing the project's code, contacting its servers or obtaining
credentials. Use a trusted checkout and give the output directory the same
protection as the source contract.

## Start with one read

With AgentQit installed, point the command at a project directory or at an
OpenAPI 3.0 or 3.1 file. Substitute your actual project and operation ID.

```sh
qa workspace onboard --source ./service --directory ./review --name inventory \
  --operation getItem --operation listItems
qa workspace list --workspace ./review --read-only
qa workspace describe getItem --workspace ./review
qa workspace doctor getItem --workspace ./review
qa workspace plan getItem --workspace ./review --param itemId=42
```

Omit `--operation` to draft every supported GET. Supplying one or more IDs
requires an exact selection. Unknown, duplicate, unsupported and non-GET
selections fail together. An existing destination is never refreshed in place.
For an updated contract, generate a second directory and review the diff.

Directory discovery searches recursively for `openapi` or `swagger` with
extensions `.json`, `.yaml` or `.yml`, ignoring case. It skips symlinks,
hidden directories, build, dist, target, vendor, node_modules, venv and
`__pycache__`. No match or several matches yields `PROJECT_CONTRACT_REQUIRED`
with candidate names. Pass an explicit filename to disambiguate or to use a
different naming convention. Cross-file parameter references require
`--contract-root` containing the source and its referenced files. Network
references are never fetched.

## Review the workspace

| File | Review before use |
| --- | --- |
| `agentqit.yaml` | Workspace name and registry path. There is no plugin or credential provider to install. |
| `operations.yaml` | Verify IDs, summaries, wire names, constraints and effects. All entries are prototypes with unverified provenance. |
| `profile.yaml` | The service points at `https://api.invalid` in environment `unconfigured`. Configure an authorized endpoint separately. |
| `onboarding.json` | Compare source paths and SHA-256 digests, selected and excluded IDs, skipped methods with reasons, and operations declaring authentication. |

The report contains review hints. `jsonResponseRefs` lists directly named local
schema references in inline JSON success responses. `schemaLinks` follows the
reachable names through object properties, items and composition. Cycles stop
at previously seen types. A missing declaration has a null entry. Empty lists
can also mean an inline schema or an unsupported reference. Response references
in other files, examples and server data are not resolved into the map.
These hints cannot establish response identity, field sensitivity, business
rules or required coverage. Use [reviewed knowledge](product-knowledge.md)
for those product relationships.

One literal top-level server URL contributes its static path only. A missing
server list defaults to the root. Multiple servers, variables, ambiguous paths
or selected operation overrides require a reviewed `--base-path` such as
`/service/api` or `/`. Use separate workspaces for distinct service roots.
The server host, query, user information, credential values and parameter
defaults are never used to configure access. Confirm auth, response field
projections and TLS separately. A GET declaration and a successful offline
plan cannot authorize a live call. Review even nominal reads for side effects.

## Reuse in Python

```python
from pathlib import Path
from qa_runtime.project_onboarding import onboard_project

result = onboard_project(
    Path("service/openapi.yaml"), Path("review-python"), "inventory",
    operations=("getItem", "listItems"),
)
assert result["compiled"] and not result["networkChecked"]
```

Pass the resulting directory to [AgentQit](python-api.md) or use the standard
[workspace commands](workspaces.md). The project controls any transformation
from a response to an observation. QA policy and the independent checks of a
[supervised pilot](supervised-cycle.md) remain separate. Authoring never
selects a model or derives expected values from the implementation.

Use [product import](getting-started.md) for a standalone draft that also
considers HEAD and OPTIONS. Both paths translate OpenAPI integer `int32` to
the intersection of the signed 32-bit range and declared bounds, including
exclusive bounds. Empty ranges, unsupported formats such as `int64`, and
bounds that would lose precision require manual review. Optional parameters
remain optional. Specify inputs explicitly when a particular page matters.
