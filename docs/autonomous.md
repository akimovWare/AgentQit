# Autonomous checks

Use `qa auto` to try a short evidence-based run against an imaginary observatory.
The built-in providers are deterministic. They do not contact a model or a live application.
The observatory has two slots. An open slot should accept reservations. A maintenance
slot must reject them.

The 0.3.1 wheel includes these commands and the [stage API](stage-decisions.md).
Get the `examples/` files from the matching source distribution or checkout.
For requirements, changes and explicit test factors, use [feature design](feature-design.md).
For a live integration, supply a trusted host, a decision provider and authorized
tools. The CLI demo always uses the synthetic observatory.

For a resumable feature check with a local reviewer, run the
[prepared Orders example](prepared-cycle.md) from the source checkout.

The [supervised cycle](supervised-cycle.md) adds optional provider decisions,
recording and replay to prepared feature checks.

[Per-fact planning](obligation-planning.md) adds project-selected search,
required and advisory checks and a local warehouse example.

## Try it offline

Run these commands in a private directory. Use the ID inside `result.run_id`
for later commands. The outer `run_id` identifies this particular CLI invocation.

```sh
qa auto doctor --profile demo --output json
qa auto run demo --request-id first --steps 1 --output json
qa auto status RUN_ID --output json
qa auto resume RUN_ID --output json
qa auto report RUN_ID --output json
```

The local database defaults to `.agentqit/autonomous.sqlite3`. Use the same
`--state PATH` on all commands to move it. Each observation is committed
before the next action. Resume opens a fresh tool session. With a pending
call, wait for the active writer lease to expire. An ambiguous call blocks
the run and retains its pending record. Review the gap before beginning
another run. An explicit `qa auto cancel RUN_ID` stops new work. A completed
report is immutable.

| Example | Execution | Product | What to inspect |
| --- | --- | --- | --- |
| `qa auto run demo` | COMPLETED | PASS | Both slot previews match their rules |
| `qa auto run demo --case defect` | COMPLETED | FAIL | Confirmed contradictions with evidence |
| `qa auto run demo --case missing` | BLOCKED | INCONCLUSIVE | A preview is incomplete |
| `qa auto run demo --case mixed` | BLOCKED | FAIL | A confirmed violation survives an unrelated gap |
| `qa auto run demo --case wait` | WAITING | Pending | No model calls until a later resume |

A successful command can report a failed product check. JSON stdout is one
standard command result. The report includes a manifest plus JSON and Markdown
renderings of the same snapshot. Use `--previous-run ID` with a fresh request
ID for a follow-up. Repeating an identical request ID retrieves the first run.
A different request under the same ID is rejected.

### Which goals can run

The current source accepts `demo` (also the default) and JSON matching either
the built-in Cedar Ridge brief or [observatory.json](../examples/autonomous/observatory.json).
The goal, site and revision must all match. The binding uses the parsed values,
so copying the file or changing JSON whitespace is safe. Both use the two
slot checks. Run the file from a checkout with the matching CLI.

```sh
qa auto run examples/autonomous/observatory.json --output json
```

The plan and status carry `mode: "demo"`. The JSON report records the same
mode and the Markdown heading identifies the demo. A different goal or source
returns `UNSUPPORTED_GOAL` (exit 7) before profile inspection or database
creation. Duplicate keys and malformed files return `INVALID_BRIEF`.
Choosing a model profile cannot change the task binding. For a project task,
embed a host with the appropriate operations and evidence rules.

Use synthetic data with local profiles. The database is private to the
operating system account. Keep the matching CLI to inspect previous runs
and start a fresh database after upgrading. See [compatibility](compatibility.md).

## Install a model extension

The [small example](../examples/autonomous/model) provides a second
implementation of `ModelProvider.decide`. Build the example in a separate
directory and install it beside the matching runtime in a clean environment.

```sh
uv build examples/autonomous/model --wheel --out-dir /tmp/meadow-wheels
uv pip install --no-deps /tmp/meadow-wheels/meadow_observer-1.0.0-py3-none-any.whl
python examples/autonomous/model/record_example.py
qa auto doctor --profile meadow --profiles-dir . --output json
qa auto run demo --profile meadow --profiles-dir . --output json
```

Only run the inventory helper on the reviewed example in an isolated build.
For normal operation, the host obtains the inventory hash from an independent
trusted build. Store profiles outside user-controlled inputs. The host checks
the distribution, version, entry point, installed file inventory, role, transport
and manifest before import. Use a clean immutable environment. In-process
Python extensions have the permissions of their host. Choose an isolated bridge
for incompatible packages or a separate trust boundary. Do not select an
executable or an endpoint from a task description.

The entry point group is `qa_autonomous.providers`. Put the static manifest
under `qa_autonomous_providers/NAME.json` in the installed distribution.
A factory receives a host-selected service for its role. The offline example
requires none. The `doctor` command neither resolves credentials nor imports
a provider. Removing the extension disables only its pinned profile.

## Embed the runner

Use `qa_autonomous.core.engine.new_run` with a validated `Plan` and a pinned
profile, persist the request, then call `Runner.drive`. Supply a repository
with compare-and-swap writes, a model and a trusted host. The host supplies
fresh grants and build checks, prepares exact inputs, performs observations
and evaluates them independently. A model receives scoped references and can
propose one action. Version one of the read loop accepts a proposal matching
the selected check or a stop. Other proposal shapes are reserved for planning
and review adapters and cannot authorize execution.

### Require one check to pass before another

Use `prerequisites` on the dependent check. For example, give `service` the
field `"prerequisites": ["clear"]` to check a maintenance slot only after an
open slot has passed. The runner follows these links even when `service`
appears first in the plan. It requires a fresh `PASS` from every listed check.
If `clear` fails or is inconclusive, the runner skips `service` without a
model call or read. The report marks it `INCONCLUSIVE` with the gap
`UNMET_DEPENDENCY`. A clock rollback before the prerequisite observation
or an expired observation blocks resume with `STALE_PRECONDITION`. Checks
can share a timestamp when the earlier observation was already recorded.

Run the [offline Python example](../examples/autonomous/prerequisites.py)
from the repository root with the development dependencies installed.

```sh
uv run --frozen python examples/autonomous/prerequisites.py
```

The example builds a validated `Plan`, saves one observation with
`Runner.drive(..., steps=1)`, then reopens a temporary SQLite database.
Only `clear` is recorded before resume. Both checks pass in two reads total.
The report keeps the original `plan_ref` and lists the evidence for `service`
followed by the evidence for `clear` in the dependent check's `refs`.
The [plan contract](compatibility.md#optional-autonomous-checks-and-single-attempt-reads)
also applies to provider proposals. The CLI observatory brief cannot set these links.

The [external provider example](../examples/autonomous/submit_plan.py) uses
only `SubmitPlan` from `qa_autonomous.sdk`. It builds a proposal with Python
tuples and checks the JSON round trip without running any operation.

```sh
uv run --frozen python examples/autonomous/submit_plan.py
```

If finalization rejects corrupt evidence, the run retains its prior state.
Reload a verified checkpoint before retrying finalization. Do not replay a pending operation.

### Connect a reader

Use `PythonReader` with an entered `qa_runtime.api.AgentQit` or `MCPReader`
with an authenticated client. Both require a pinned read definition and a
digest of the resolved input. The host must bind the endpoint, environment,
account and transport retry policy in its deployment. A dedicated session
joins a response to one journal record. Project the result onto allowed
fields before retaining evidence. Neither reader exposes a mutation tool.

The [offline experiments](autonomous-experiments.md) compare frozen records
and count missing decisions and unknown costs separately. They do not
measure real model quality without independently collected trials.
