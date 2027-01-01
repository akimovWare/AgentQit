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

## Paired trials and telemetry

Run the scripted candidate with a fixed shuffle seed and a per-trial deadline in seconds.

```sh
uv run python -m tools.orders_lab.trials --seed 17 --deadline 90
```

The six fresh instances pair each of three requirements with a clean and a
faulty implementation. In addition to UI cancellation, the runner checks
that a confirmed creation replayed once with the same input and key leaves
exactly one order, and that cancelling A preserves B. The latter checks
both IDs via independent reads. Replay is an explicit test step following
success. A timeout never triggers a second mutation. The scripted candidate
also performs discovery, a dry plan and one deliberately invalid search
in every session. The command requires three verified passes and three
verified failures for this control.

The local `Trace` records experiment, trial, task, agent, revision, prompt
and harness versions, seed, deadline and session. Each client event has
a call ID, monotonic offset, duration, status, retry count and optional
run ID. The bridge makes a single request per decision with no retries.
The collector prefers structured MCP output and falls back to JSON text
once. Rejected requests without a server result still count as tool calls.
Only session operations join to the complete journal, with one distinct
run ID per attempt. Mismatches invalidate verification. Inspect
`run_trial(...).trace` locally after awaiting the trial. Events are kept in
memory and exclude arguments and responses.

Only aggregate JSON goes to stdout. Precision divides verified findings by
all FAIL claims. Recall divides them by all defective instances. Each clean
FAIL claim counts as a false alarm, even when unsupported. Inconclusive
runs include missing evidence and infrastructure errors. Time to first
verified defect includes earlier trials. Cost per finding divides the whole
batch cost by verified findings. Undefined ratios, missing first findings
and totals with missing telemetry use JSON null. Scripted calls consume
zero tokens and cost zero.

### Scripted baseline and negative controls

```sh
uv run python -m tools.orders_lab.trials --check-baseline
uv run pytest tests/lab tests/autonomous/test_design.py
```

The [recorded run](../tools/orders_lab/baseline.json) pins the task order
before shuffling, seed 17, 90 seconds per trial, scripted candidate, harness
and prompt versions. The browser suite compares these settings and the
`expected` counters. All three clean builds must produce verified PASS and
all three defective builds verified FAIL. Missing cost or token measurements
fail comparison. The six rejected calls are deliberate invalid searches.
Environment versions, source revision, first finding time and polling-dependent
counts describe the reference run. They can vary across CI hosts. To refresh,
review a fresh scripted run and commit its provenance and counters together.
The check rejects a model endpoint. These figures measure the scripted control.

The following offline controls run separately from the six trials.

| Input | Expected observation |
| --- | --- |
| Another order's UUID on the API read | The claim is unsupported |
| Final UI observation absent or truncated | A complete API read alone cannot verify the claim |
| Matching UI status from an older build | The current check stays INCONCLUSIVE |
| Requirement moves from 3 to 10 credits, factors still cover 2–4 | The independent coverage check finds 9, 10 and 11 missing for a pass holder |

The [credit control](../tests/autonomous/test_design.py) uses the feature
design example. The table designer relies on reviewed factors and can report
complete table coverage even when the requirement changed. It does not infer
new numeric boundaries from prose. Updating the factors closes all three gaps.

### Optional model bridge

Supply both `--endpoint http://127.0.0.1:8080/decide` and
`--revision local-v1` to use your own trusted loopback HTTP service. Pin
its model revision and record it with your local settings. No provider SDK,
credentials or external requests are required. The JSON POST body contains
`revision`, `role`, `prompt`, `seed`, public `task`, allowed `choices` and
`history` entries with action, reference (`ref`) and synthetic value.
Honor the seed if supported. Return one action per request or one final
verdict citing run IDs in order. For example, a decision and a final
response could look like these.

```json
{"action":"create","tokens":42,"cost":0.001}
```

```json
{"verdict":"PASS","refs":["first","second","third"]}
```

Use actual references from history. Report total request tokens and cost
in one consistent unit when known. Omit unknown fields. Each trial allows
up to 32 decisions. API tasks require the steps in the public task order.
The runner owns operation inputs and enforces the action restrictions.
The loopback bridge is optional and CI uses scripted controls only.

## Comparing team policies

Use the same browser setup as above. Run the full matrix locally.

```sh
uv run python -m tools.orders_lab.teams --seed 17 --target 1 \
  --calls 160 --tools 95 --tokens 100000 --seconds 120
```

The runner shuffles the same three pairs once per arm using the given
seed. Each assignment gets fresh in-memory Orders state, its own MCP
session and, for UI work, its own browser session. IDs and elapsed times
vary. Only synthetic inputs are supported. Use `--arm` and `--regime`
to select a single row.

| Arm | Allocation |
| --- | --- |
| `single` | One generalist processes the shuffled batch in order. |
| `independent` | Three workers each receive the entire batch independently. |
| `static` | Three workers take every third case from different starting positions. |
| `coordinated` | A coordinator assigns three queues using public requirements. The scripted coordinator weights browser work three times as heavily as API work. |

The `budget` regime shares all three limits across the team. Every model
decision, coordinator proposal, MCP call, rejected request, retry and
journal judgment costs one call. MCP calls and the judge also consume
tool credit. Opening reserves credit for closing. Exhaustion stops further
admissions. A decision reserves up to `--per-request` tokens (default
1024). The bridge must enforce the supplied limit across input and output
and disable hidden retries. Workers wait for outstanding
reservations when the available balance reaches zero. Known unused credit
returns to the team.
Missing usage consumes the reservation and leaves reported usage null.
A bridge reporting excess usage stops the batch with `bridge_overrun`.
The runner cannot undo work inside a misconfigured bridge. Scripted
decisions cost zero tokens.

The `deadline` regime uses a common wall-clock limit including planning,
queueing and verification. It measures spending without the three aggregate
caps. The request ceiling and the following safety limits apply in both
regimes. Up to `--parallel` assignments (default three) can hold a slot.
A single writer owns the entire case including both orders. Contenders
wait until cleanup completes. A lease starts on acquisition and lasts
at most `--lease` seconds (default 60). Timed-out work cannot earn credit.
Cleanup can finish after the cutoff. No mutation is retried. A lost write
response fences further writes in that session. When time and budget
permit, the runner reads the list once to check for a visible effect. A
missing response remains inconclusive even when the effect is visible.

### Reading results

Each row reports completed and incomplete work. Coverage divides distinct
cases with journal-verified outcomes by six. Recall divides distinct
verified defects by three. Only proofs of the same requirement on the same
seeded case collapse together. Every clean FAIL claim is a false alarm.
Repeated attempts that reach execution count as duplicate work. Queue time
sums the intervals from allocation to lease acquisition for started
assignments, including time behind earlier work in a worker's queue.
Coordination calls, tokens and cost are included in the corresponding
totals. Time to target runs from batch start to the first time verified
recall reaches `--target`. A miss keeps `target_reached` false and
`target_seconds` null. Keep missed targets in comparisons. Repeat with
multiple seeds before drawing timing conclusions.

For example, one local scripted run with the settings above produced these
counts. Polling and concurrent scheduling can change the exact totals.

| Arm | Budget calls | Budget findings | Deadline calls | Deadline findings | Deadline repeats |
| --- | ---: | ---: | ---: | ---: | ---: |
| Single | 126 | 3 | 126 | 3 | 0 |
| Independent | 160 | 2 | 378 | 3 | 12 |
| Static | 126 | 3 | 126 | 3 | 0 |
| Coordinated | 127 | 3 | 127 | 3 | 0 |

### Pinned local roles

Both roles default to the scripted control. Reuse the same endpoints,
model revisions, settings, seed and checkout to compare local bridges.

```sh
for arm in single independent static coordinated
do
  uv run python -m tools.orders_lab.teams --seed 17 --arm "$arm" \
    --worker-endpoint http://127.0.0.1:8080/decide --worker-revision local-v1 \
    --coordinator-endpoint http://127.0.0.1:8080/allocate --coordinator-revision local-v1
done
```

The worker receives the decision protocol above with `token_limit` and
role `generalist` or `worker-0` through `worker-2`. Only the coordinated
arm calls the coordinator. It receives `revision`, `seed`, `token_limit`,
`prompt`, `role`, `workers`, a zero-based `attempt` and public `tasks` in
shuffled order. Return three queues that cover each index exactly once,
for example `{"queues":[[0,3],[1,4],[2,5]],"tokens":50,"cost":0.001}`.
One invalid proposal allows one charged retry. The coordinator cannot
change resource limits or call tools. Keep the local configuration and
revision pins with the experiment. Only aggregate counters and numeric
settings appear in the output.
