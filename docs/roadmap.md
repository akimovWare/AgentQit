# Roadmap

## Supported capabilities

- Local YAML workspaces and explicit credential/auth providers.
- HTTP, PostgreSQL, Kafka, S3, and Kubernetes operations.
- [Selective transport dependencies](distribution.md#choose-dependencies-for-a-source-build) since 0.2.0.
- [Ranked catalog search and filters](interface-comparison.md#discovery), typed input descriptions and offline planning.
- [Async Python embedding](python-api.md) with managed workspaces and task sessions.
- Agent-controlled Playwright through task-owned MCP and Python sessions.
- Context isolation, scoped references, [file and SQLite journals](workspaces.md#session-evidence-storage),
  and private artifacts.
- Versioned configuration schemas, plugin contracts, and package validation.
- [Offline autonomous checks and extension contracts](autonomous.md).
- [Feature design and host-controlled execution](feature-design.md).
- [Stage decisions](stage-decisions.md) and [independent review](qa-workflow.md).

## Development priorities

- Richer operation descriptions and evaluation of terminology on independent catalogs.
- Independent agent evaluations across CLI and MCP hosts.
- A CLI browser-session interface.
- Broader platform coverage.

These items are outside the supported API. Scope and compatibility are defined
in [the architecture](architecture.md), [plugin API](plugin-api.md), and
[compatibility policy](compatibility.md). Package releases follow
[the release process](releases.md).
