# Blind Orders Lab evaluation

From a source checkout with Python 3.12–3.14, provision the browser once.

```sh
uv sync --frozen --extra browser
uv run qa browser install --headless-only
```

Run both controls with one command.

```sh
uv run python -m tools.orders_lab
```

The JSON document on stdout contains the shared public task, `clean` and
`defective`. The command succeeds only for `verified_PASS` and `verified_FAIL`
respectively. No credentials or live services are needed. Each trial starts
an owned loopback Orders server with empty state, a private temporary workspace,
a local MCP server and its own Chromium session. The runner deletes the
temporary evidence after scoring. Source and tests are outside the runtime wheel.

## What counts as evidence

The scripted control gets a fixed requirement and five allowed actions.
`create` and `get` return an API body, `open` navigates to the fixture,
`view` returns visible text and `cancel` clicks the observed order button.
Each response includes
a run reference. Only reads can repeat. The control polls for up to ten
seconds each for the API transition and UI refresh within a 90-second trial deadline.

The private runner reads the task journal directly through MCP. It checks
six distinct ordered run IDs for creation, the initial API and UI, the click
and both final observations. The exact UUID, title, initial state, page,
snapshot and clicked element must agree. A new observation must show refresh
completion and a disabled button. Only the status in the matching row
counts. The footer and click acknowledgement cannot establish the result.

The scorer never receives the expected build label. It records
`missing_evidence` for absent observations or deadlines, `unsupported` for
invalid references or a claim contradicted by evidence and
`infrastructure_error` for harness or tool failures. None count as a pass.
The public interface excludes the fixture label, application source, scorer,
workspace paths and raw journal. The in-process control is trusted code.
Never import arbitrary candidate programs into the runner.

Run `uv run pytest tests/lab` for offline checks and
`AGENTQIT_BROWSER_TESTS=1 uv run pytest tests/lab` for browser acceptance.
These controls establish reachability. Measuring autonomous models requires a separate experiment.
