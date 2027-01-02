# Compatibility policy

Package updates and configuration migrations are separate actions.
AgentQit preserves workspace files during installation, startup, planning, and
upgrade.

## Python and platforms

Supported interpreters are standard CPython 3.12, 3.13, and 3.14 on macOS and
Linux. For each version, Linux CI runs the offline suite, builds the package,
checks an isolated installation, and runs Chromium acceptance tests.
Free-threaded Python, PyPy, and Windows are outside the tested support matrix.
See [verification](verification.md).

## Versioned contracts

| Surface | Current contract | Promise |
| --- | --- | --- |
| Workspace manifest | `apiVersion: agentqit/v1` | Existing valid v1 manifests keep their meaning in 0.3.x |
| Profile | Referenced by a v1 workspace | The reviewed v1 profile fields/defaults follow the same policy |
| Operation catalog | `apiVersion: qa.runtime/v1` | Existing declarations remain accepted in 0.3.x |
| [Python embedding](python-api.md) | `qa.python/v1` | Documented imports, calls and defaults remain compatible in 0.3.x |
| CLI/MCP/Python results | `schema_version: "1.0"` | Envelope fields, meanings, exit codes, and uncertain-outcome semantics remain compatible in 0.3.x |
| [Product knowledge](product-knowledge.md) | `qa.knowledge/v1` | Optional guide payload. Build the example plugin and runtime from the same revision |
| Product plugins | `qa.product/v1` and the [documented Python surface](plugin-api.md) | Pin the exact tested AgentQit version |
| Local session/journal state | Internal | Finish and close tasks before upgrading; active sessions are not portable across versions |

Profile filenames are user choices. `qa.yaml` and the generated `profile.yaml` use
the same schema. Credentials remain in their explicitly selected external source.

## Local work database after 0.3.1

The experimental task ledger uses internal schema 2. Stop hosts and follow
the [explicit work upgrade](task-ledger.md#upgrade-a-v1-work-database) for
existing version 1 work files. This change leaves execution journals and
the CLI result envelope intact. The [project board](work-host.md) adds
read-only commands under `qa work`.

## Project authoring after 0.3.1

[Workspace onboarding](project-onboarding.md) adds a local authoring command
and a Python helper. The resulting workspace uses the existing v1 contracts.
The review report is an authoring aid outside the runtime contracts. Existing
workspace files and MCP tools are unchanged. Re-importing OpenAPI can now
include additional integer `int32` operations. Review the new draft before
replacing any approved operation list.

## Observatory demo after 0.3.1

The [demo CLI](autonomous.md#which-goals-can-run) keeps the same arguments
and command envelope. Unbound briefs now stop with `UNSUPPORTED_GOAL`
(exit 7). Use a host-defined plan for other tasks. Demo mode is part of
the plan reference, status and report. Existing unmarked plans retain their
original references. The demo CLI refuses to open unmarked runs as demos.
Finish pending work and export reports with the original version before
upgrading. Use a new `--state` file for new runs. No automatic rewrite occurs.

## Scoped workspace owners

[Host-issued access](scoped-orders.md) is opt-in. Existing workspaces,
unscoped calls, result envelopes and journal formats are unchanged.
A scoped host uses product-defined result fields and opaque attempt IDs on
both Python and MCP. Pin the example plugin, QA rule and runtime together.
To withdraw a grant, close the owner and its sessions. Keep the old
workspace private. Never fall back to an unscoped host for a restricted client.

## Feature design

[`qa auto design`](feature-design.md) reads local `qa.feature/v1` files and
returns a design without executing checks. It leaves `qa run`, `qa auto run`
records, workspace execution, product discovery and the MCP toolset unchanged.
Feature adapters are experimental and require an exact version pin.

## Catalog discovery

[Catalog search](interface-comparison.md#discovery) now ranks results by
default. Use `--mode substring` or `mode="substring"` for the earlier literal
matching and ID order. Existing discovery fields remain available. A
product CLI `--search` request now returns at most 20 matches by default.
Use `--limit` and `--offset` and compare the next offset with `total` to
read every match. Unpaged product listings without search options retain
the full result, including filter-only calls. Unknown HTTP service filters
now produce `INVALID_SERVICE_FILTER` instead of a silent empty result.
Use declared service keys with exact case. Blank filter entries are invalid.

## Session journal backup and rollback

The optional v1 workspace field [`sessions.evidenceBackend`](workspaces.md#session-evidence-storage)
defaults to `file`. Setting it to `sqlite` affects newly opened sessions
only. There is no automatic migration, copying, or fallback on failed
writes. The public result schema and existing file-journal format are unchanged.

1. Finish tasks and stop all hosts and writers before copying anything.
   After an interruption, preserve the entire session directory, including
   any SQLite rollback journal (`evidence.sqlite3-journal`). Never delete a
   sidecar to clear a lock or copy only a live database.
2. Copy the manifest and complete private `.agentqit/runs` tree to an
   access-controlled backup. Preserve the session directory names, ownership
   and permissions. Include browser artifacts only in storage approved for
   their sensitive contents. Check retention policies before making copies.
3. Test a restore in a separate private directory using the same runtime
   version and original session names. Run `qa run show --run-dir` with
   the restored journal directory. Check the case, attempt IDs, pending
   count and retained outcomes. Avoid merging files from different backups.
4. To return to files, remove `evidenceBackend` and restart the host. Remove
   the field before installing an older build that rejects unknown keys.
   Keep a compatible build available for inspecting existing SQLite journals.
   Restore a backup with hosts stopped into an empty location. A restored
   journal provides evidence only and does not restore active sessions or
   reverse external writes.

## Backend dependency transition

AgentQit 0.2.0 made backend SDKs optional. Published
0.1.x installations retain the previous dependency set. The existing index
range `>=0.1,<0.2` keeps upgrades on that series. Keep this constraint until
you have selected the [required extras](distribution.md#choose-dependencies-for-a-source-build).
For 0.2.x and 0.3.x, `[postgres,kafka,s3,protobuf]` restores all previous
backend SDKs and `[full]` also includes Playwright. Browser binaries remain
separate. Use a clean environment to test one offline plan per transport.
No YAML, plugin API or result schema migration is required. To roll back,
restore the tested runtime and plugin pins and restart the host.

## Package versions

Use PEP 440 versions: for example `0.1.0`, `0.1.1`, and `0.2.0rc1`.

- A patch release (`0.1.0` to `0.1.1`) fixes behavior while preserving these contracts.
  Bug fixes can change incorrect observations; document changes in the changelog.
- During 0.x, a minor release can change a documented extension interface. Publish
  the changes, tested plugin versions, and migration instructions before adoption.
- An incompatible YAML change requires a new schema identifier, even during 0.x.
  Do not change the meaning of an existing field under the same identifier.
- Additive optional fields need schema review. Consumers should tolerate documented
  additive result fields; producers preserve existing required fields and types.
- A security fix can intentionally reject a previously accepted unsafe configuration.
  Explain the rejection and a safe migration explicitly.

Unknown schema versions and extra configuration fields fail closed. There is no
implicit downgrade, coercion to an unsupported schema, or automatic file migration.
The profile has no independent version tag; its compatibility is governed by its
workspace/catalog contract and the package policy above.

## Reviewing a contract change

The checked-in [JSON Schemas](schemas/) are a review baseline. They include public
YAML aliases and the result envelope. They are not a replacement for compilation
or behavioral validation.

```sh
qa workspace schema
uv run python tools/export_contracts.py --check
```

CI checks both these snapshots and a frozen v1 consumer workspace. To refresh
snapshots after reviewing an intentional compatible addition:

```sh
uv run python tools/export_contracts.py
```

Review the schema diff, document the change, and keep the old consumer fixture.
For an incompatible revision, add a new baseline and explicit migration guidance
instead of replacing the old contract silently. Schemas cannot prove preservation
of runtime semantics; behavioral tests remain necessary.

## Opt-in HTTP body encodings

The v1 catalog accepts [HTTP forms, files and raw bodies](workspaces.md#http-forms-files-and-raw-bodies)
through `config.bodyKind`. Omitting it keeps the existing JSON behavior.
The optional `--upload` argument applies to product and workspace `plan`
and `invoke`. The result envelope and MCP tools are unchanged. Before
rolling back, restore the earlier catalogs and remove the new flag from
scripts. Older versions reject these declarations.

## Opt-in decimal request parameters

The v1 catalog adds an optional [decimal input declaration](workspaces.md#exact-http-request-decimals)
for HTTP JSON body numbers. Existing `number` parameters keep their previous
normalization and serialized registry representation. `httpResponseDecimals`
remains an independent response setting. The profile, workspace and result 1.0
schemas are unchanged. Older releases reject the new catalog field. Restore a
compatible catalog before rollback and verify any loss of precision is acceptable.

## Patch 0.1.3

Existing profiles retain floating-point HTTP response decoding. Opt in by
setting `httpResponseDecimals: true` to retain fractional JSON values as exact
decimal strings in CLI output, MCP results and evidence. JSON integers stay
integers. Remove the new setting before rolling back to 0.1.2.

## Patch 0.1.2

Existing single-host PostgreSQL profiles use the same DSN, credential references,
and TLS configuration. To enable selection of a writable host for new connections,
add host entries and `target_session_attrs=read-write` to the existing `dsn` field.
See [PostgreSQL connections](workspaces.md#postgresql-connections).

## Patch 0.1.1

Vault-backed workspace CLI and MCP operations construct the credential source
correctly and honor an explicitly supplied application credential environment.
Existing profiles, operation catalogs, and result schemas remain compatible;
offline planning does not retrieve credentials.

## Upgrades and rollback

Finish tasks, stop MCP, back up the workspace, read release notes, and update the
application separately. Re-provision browser binaries if Playwright changed, then
restart the host. Use `qa --version` or `agentqit-mcp --version` to identify the build.

For an incompatible change, migration instructions must identify changed fields,
provide before/after YAML, describe the offline validation command, and explain
rollback. Migration tools must write a new file or require explicit opt-in and a backup.
The v1 schema has no migration command.

## Patch 0.3.1

The [stage API](stage-decisions.md#compact-reasons) adds optional compact
reasons and position-independent event payloads. Existing proposals and
stage events omit `ref_kind` by default. A typed return includes this
field, so use the matching SDK on both sides before enabling it. An older
strict reader rejects the additional field. Finish ongoing runs on their
original version. The host still owns its journal and no stored data is
migrated. The matching Orders and Meadow examples pin `agentqit==0.3.1`.

## Upgrading to 0.3.0

The 0.2.x constraint `>=0.2,<0.3` excludes this release. To upgrade, use
[`>=0.3,<0.4`](distribution.md#install-from-pypi) with the same extras.
Pin a reviewed version in CI. Existing v1 workspaces and catalogs need
no migration. The `qa.python/v1` API and result envelope remain unchanged.

Build the Orders plugin and Meadow provider from the matching source if
you use them. Both require `agentqit==0.3.0`. Pin experimental feature and
[stage API](stage-decisions.md) integrations to the tested version. Finish
runs on their original build and start new runs after upgrading. Restoring
experimental run state across versions is unsupported.

## Optional autonomous checks and single-attempt reads

The [autonomous commands](autonomous.md) use a separate store and provider
group. Existing session journals and the `qa run` commands keep their meaning.
Never resume a pinned run with a different provider or profile revision.

The HTTP service field `retryUnauthorized` defaults to `true`. With an
auth provider, a 401 allows one retry for reads and for writes with an
`Idempotency-Key`. Set `retryUnauthorized: false` to invalidate stale
credentials and return the first 401 without retrying. This setting does
not control external proxies. Older versions reject the field. Remove it
before rollback only if the default retry policy is acceptable.

In an executable `Plan` or an SDK `SubmitPlan` proposal, `prerequisites` is
the only field for dependencies between checks. Its JSON value is an array
of unique check IDs from the same plan. Use `[]` for an independent check.
The host's `Check` defaults to an empty tuple in Python. An SDK proposal
requires an explicit tuple in Python or an array in JSON. Both forms reject
unknown fields, duplicate check IDs, unknown references and cycles. Pass
raw JSON to `model_validate_json` so repeated keys are rejected before
conversion to a dictionary can discard an earlier value.

The order of checks and their prerequisite lists is preserved in the plan
JSON and contributes to `Plan.ref`. Changing a link requires a new run.
Keep the plan and provider schema pinned for the lifetime of a run. Resume
uses the saved plan and leaves published snapshots unchanged. See the
[offline example](autonomous.md#require-one-check-to-pass-before-another).

## Feature audit and exploration

Use `Audit.skip_exploration(reason, now)`. Hosts based on earlier development
snapshots must supply the second argument. Pass the same current UTC
`Stamp` used for the host's coverage check.
The pure audit has no clock and cannot infer freshness from the most recent
record. A nonblank explanation alone no longer permits a skip. Resolve
outstanding obligations first, collect an exploratory observation, or report
an explicit stop. An accepted skip still requires audit. See the
[host decision example](feature-audit.md).

The experimental Python `Audit` and `Report` include an optional
`challenges` array only after a host challenges evidence. Existing documents
load with an empty history. Readers that reject unknown fields need the
matching version to read a challenged document. The original observation
references, plan and journal remain unchanged.

## Partial feature sources and optional review

Complete `qa.feature/v1` documents can omit `Source.unavailable` and
`Objective.source_pins`. When any objective opts in, execution requires
separate host confirmation through `pins=`. Unassigned objectives require
confirmation of the entire snapshot. Older readers reject the optional fields. Finish
the run with its original version and use a fully verified snapshot before
returning to older software. See [partial sources](partial-sources.md).

[Workflow](qa-workflow.md) adds an optional Python layer over `Audit`.
Existing audit snapshots remain readable. New feature target bindings
include each factor's location. Earlier bindings cannot attest to that
distinction. Rebuilding an earlier plan with this runtime requires fresh
evidence for the changed bindings. Finish active runs on their pinned
runtime. Save the entire workflow to resume independent review. An audit alone
cannot restore that decision.
