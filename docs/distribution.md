# Installation and updates

The `agentqit` Python distribution provides the `qa` CLI, `agentqit-mcp` server,
and shared runtime. Configuration lives in a separate workspace containing YAML
catalogs, a profile, and credential references. Ordinary integrations require no
Python code or runtime checkout.

Supported interpreters are standard CPython 3.12, 3.13, and 3.14 on macOS and Linux.
The commands below select Python 3.12; use `--python 3.13` or `--python 3.14` to
select another supported version.

<a id="choose-dependencies-for-a-source-build"></a>

## Choose dependencies

Backend SDKs have been optional since 0.2.0. Before changing a 0.1.x
constraint, select the extras needed by your catalogs and plugins.
The same extras apply to PyPI, Git and local wheels.

| Selection | Included capabilities |
| --- | --- |
| `agentqit` | CLI (including `qa auto`), MCP stdio, Python API, provider SDK, HTTP, built-in auth, YAML discovery and Kubernetes reads through a separately configured `kubectl` |
| `agentqit[postgres]` | PostgreSQL through asyncpg |
| `agentqit[kafka]` | Kafka consume, publish and offsets through aiokafka, with JKS truststore support |
| `agentqit[s3]` | S3 request signing through botocore |
| `agentqit[protobuf]` | Descriptor-set codecs for selected database columns or Kafka values |
| `agentqit[browser]` | Playwright Python bindings. Provision the browser binary separately. |
| `agentqit[postgres,kafka,s3,protobuf]` | The previous default backend dependency set |
| `agentqit[full]` | All of the above Python dependencies, including Playwright |

Combine extras as needed, for example `agentqit[kafka,protobuf]`. JSON, UTF-8
and base64 codecs require no extra. The base includes the safe XML parser used
by S3 handlers, including those with an injected transport. Kubernetes requires
a trusted executable and explicit context. No extra installs that executable.

A mixed registry can be searched and described in the base installation.
Planning or invoking a selected operation requires its adapter and selected
codecs. Whole-registry `qa config validate` selects every operation. An absent
SDK returns exit 4, `OPTIONAL_DEPENDENCY_UNAVAILABLE`, the required extra and
`execution_outcome: not_sent` before transport I/O. Install the indicated extra
in the same environment and restart the host. Keep all extras your other
operations still need. Browser startup retains its own dependency diagnostic.

The base wheel includes [offline QA commands](autonomous.md) and the
[stage API](stage-decisions.md). The source distribution and checkout
also contain `examples/`, including the separately built Orders plugin
and Meadow provider. A live model requires your own integration.

## Install from PyPI

With uv installed:

```sh
uv tool install --python 3.12 'agentqit[full]>=0.3,<0.4'
qa browser install --headless-only
qa workspace init --directory ./my-service-qa --name my-service
```

For backend-only use, select `'agentqit[postgres,kafka,s3,protobuf]>=0.3,<0.4'` and omit browser provisioning.
The version range accepts compatible 0.3.x updates. Adopt a new minor series
after reading its migration notes. CI integrations should pin a reviewed version.

uv installs executables on `PATH` and isolates dependencies from other projects.
`uv tool update-shell` adds its executable directory when needed. See
[uv tools](https://docs.astral.sh/uv/guides/tools/).

## Install from Git

With uv installed, on macOS or Linux:

```sh
uv tool install --python 3.12 'agentqit[full] @ git+https://github.com/akimovWare/AgentQit.git@main'
qa browser install --headless-only
qa workspace init --directory ./my-service-qa --name my-service
```

For HTTP-only use, omit `[full]` and browser provisioning. For all backend
transports, select `[postgres,kafka,s3,protobuf]`. Use a commit SHA to pin a
source revision.

## Install a built wheel

```sh
uv tool install --python 3.12 /absolute/path/to/agentqit-0.3.1-py3-none-any.whl
```

For all optional SDKs in a locally built source wheel, use the wheel
filename produced by that checkout. The example uses its current version.

```sh
uv tool install --python 3.12 'agentqit[full] @ file:///absolute/path/to/agentqit-0.3.1-py3-none-any.whl'
qa browser install --headless-only
```

## Workspace

```text
my-service-qa/
  agentqit.yaml      # Profile, catalogs, auth, browser/session policy
  profile.yaml       # QA endpoints and credential-provider configuration
  operations/        # Reviewed operations
```

The profile can be named `qa.yaml` by setting `profile: qa.yaml` in the manifest.
Credentials come from an explicit provider such as environment variables or Vault;
YAML stores references rather than secret values. Follow [workspace setup](workspaces.md)
for declarations and offline checks.

Configure the MCP host to launch `agentqit-mcp` with
`--workspace /absolute/path/to/my-service-qa`. Browser use also requires
[configured origins and policy](browser-runtime.md).

## Updates

The constraint `>=0.2,<0.3` keeps an installation on 0.2.x. To
[adopt 0.3.0](compatibility.md#upgrading-to-030), change the constraint
to `>=0.3,<0.4` and retain the extras your catalogs and plugins use.
Close tasks and stop MCP.
Install the new build in a clean environment with the required extras and
compatible, reviewed plugin versions. To preserve the previous backend set
while testing a local wheel, run the following in a disposable environment.

```sh
uv venv /tmp/agentqit-check --python 3.12
uv pip install --python /tmp/agentqit-check/bin/python \
  'agentqit[postgres,kafka,s3,protobuf] @ file:///absolute/path/to/agentqit-0.3.1-py3-none-any.whl'
/tmp/agentqit-check/bin/qa workspace doctor OPERATION --workspace /absolute/path/to/workspace
```

Replace `OPERATION` with a representative ID for each transport. Reinstall
the tool with `uv tool install --force` and the same source, plugin selection
and complete list of extras when ready. To stay in the current release
series, retain the original index constraint and use the ordinary update.

```sh
uv tool upgrade agentqit
```

uv respects the source and version constraints used at installation. Git and local
wheel installations do not track PyPI releases. Reinstall from the index to select
that source. An exact `==` constraint stays pinned during normal upgrades.

Finish tasks and stop MCP before updating, then restart it. Running processes keep
loaded code. Workspace YAML and credentials are outside the installation and are
not overwritten. When Playwright changes, provision matching binaries again:

```sh
qa browser install --headless-only
```

See [Playwright browser versions](https://playwright.dev/python/docs/browsers).
There is no background auto-updater or update-notification service.

## Pinning and rollback

To select or roll back to a specific published version:

```sh
uv tool install --force --python 3.12 'agentqit[browser]==0.2.0'
qa browser install --headless-only
```

The version must exist on the selected source. Rollback requires compatible
workspace configuration. See [compatibility](compatibility.md).

## Product plugins

Local catalogs and built-in auth cover ordinary integrations. Plugins package
reusable catalogs, custom auth/TLS composition, or operation handlers. They execute
trusted Python code and must share the application's environment:

```sh
uv tool install --python 3.12 --with YOUR_PLUGIN 'agentqit[full]>=0.3,<0.4'
```

`YOUR_PLUGIN` is the plugin's distribution name. This index example requires the
specified packages to be published; local wheel paths are also accepted. Plugin
version constraints must match their tested runtime. See [the plugin API](plugin-api.md).

The [release guide](releases.md) covers build validation and maintainer-controlled
publication. [MIT](../LICENSE) covers AgentQit; dependencies retain their own licenses.
