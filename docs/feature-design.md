# Test design from a feature

A garden offers evening visits to pass holders with three or more credits.
The previous threshold was five. The interesting cases include the exact
threshold, both sides of it, and visitors with enough credits but no pass.

Run the installed CLI from the root of the unpacked source distribution
or checkout to use the sample file. You can also pass your own local file.

```sh
qa auto design examples/autonomous/pass-check.json --output json
```

This offline command expands the six cells of a decision table. In
`result.design`, inspect `proposal.cases`, `reused`, and `gaps`. The output
also includes source references and a fingerprint. `executed` is false.
Use synthetic or explicitly approved, sanitized input. Treat the returned
text and any saved reports as private.

## Source and model boundaries

A [feature document](../examples/autonomous/pass-check.json) identifies the
version being tested, the requirement text, change excerpts and optional
previous cases. Only requirements and approved contracts can anchor a
business expectation. Diffs identify risk. An incomplete source, a missing
change, a blocking question or an untested requirement stops full execution.

An embedding host implements `Designer` from `qa_autonomous.sdk.design`.
`analyze` extracts behavior, change references, risk and priority.
`propose` supplies scenarios and uses feedback to replace a flawed proposal.
The default loop continues while each revision removes open obligations.
A repeated proposal or a revision with no progress stops refinement. Only an
explicit caller policy can set an attempt ceiling.
A designer can describe exploratory cases without binding them to an oracle.
They remain gaps. A host should cap prompt sizes and model spending, enforce
a deadline, redact documents and isolate the model from credentials and tools.

The host controls each objective and its integer factor levels. Use integer
minor units where precision matters. For a boundary, include the adjacent
levels on both sides. Choose a full table or pairwise coverage. For example,
the rule for an evening visit belongs in the trusted host and can be evaluated
without the service response.

```python
def oracle(objective, vector):
    if objective.name != "evening":
        raise ValueError("Unknown rule")
    values = {v.name: v.value for v in vector.values}
    return values["passes"] == 1 and values["credits"] >= 3
```

## From design to observations

For a runnable offline example with exploration, targeted follow-up and a
replayable report, see [Choosing the next QA step](feature-audit.md).

The Python entry point for the complete loop is
`qa_autonomous.feature.agent.FeatureAgent`. Supply four dependencies.

| Dependency | Responsibility |
| --- | --- |
| `snapshot(key)` | Verify access and return a bounded, revision-pinned `Feature`. Include all mandatory source references. |
| `designer` | Return typed analysis and scenario proposals. The offline `TableDesigner` expands explicit objectives deterministically. |
| `inventory(design)` | Use `feature.catalog.discover` with reviewed operation definitions, hashes, permits and contract bytes. |
| `execution(prepared)` | Enter a task-owned context and yield an `Executor` with a trusted host, inventory, actor and transitions. Close all sessions on exit. |

```python
from qa_autonomous.feature.agent import FeatureAgent

async def assess(key, request_id, snapshot, designer, inventory, execution):
    agent = FeatureAgent(snapshot, designer, inventory, execution)
    assessment = await agent.run(key, request_id)
    if assessment.result is None:
        return {"executed": False, "gaps": [g.model_dump() for g in assessment.gaps]}
    return assessment.result.model_dump(mode="json")
```

For separate inspection and approval, use `inspect(key)` followed by
`execute(request_id, prepared)`. Both paths recheck the source and inventory
before opening the executor. Pass the original inspected task unchanged.
Renaming or reassigning cases invalidates its approval. A changed input
requires a new inspection.
For a partial design, use the [host decision loop](feature-audit.md)
and pass the exact `execute` targets as `observe=step.targets`. This read-only
path validates each selected binding. A successful subset leaves the
unresolved obligations open. The ordinary `run` path remains strict.

When a read is missing, a host can authorize a single GET by service,
operation ID, exact path, parameter names and a SHA-256 digest of trusted
OpenAPI JSON. The shared importer compiles the declaration without I/O.
The host can mount it in a private workspace for this task. Review the
response fields and transport permissions before issuing a permit. Server
overrides, authorization declarations, external references, write methods,
unexpected headers and catalog collisions require separate authoring.
The model cannot extend a grant by naming a capability.

## Data preparation and recovery

The fixture host leases a subject, then re-reads its state. A bounded search
over approved state changes finds a route to the required preconditions.
For instance, if a pass costs 20 credits and the test requires three credits
after purchase, a visitor with two credits needs 21 more. Only the next
action is attempted. Its inputs are bound to an exact authorization. The
host must check the current grant and generation immediately before I/O.

Use QA-only workspaces with independent host and caller opt-in. The host
must durably reserve each intent, fence other workers and bind its
idempotency key before sending. A repeated reservation triggers observation
only. A missing reply requires independent reconciliation. Keep ambiguous
subjects quarantined through worker restart until the effect is known.
A host owns persistence and recovery. The feature API does not silently
reuse the observatory journal.

A conclusive pass requires all mandatory cells. A mismatch needs two
distinct, correlated observations against the same build and stable
preconditions. Conflicting readings remain inconclusive. A confirmed
failure survives gaps elsewhere. See the [fixture tests](../tests/autonomous/test_feature_runner.py)
and [read generation tests](../tests/autonomous/test_inventory.py) for
minimal host and transport examples.

## Updating a step catalog

A host can deliver reviewed step data without restarting a worker. For a
museum pass, the host can add the admission preview for new runs while a
visitor already waiting for a gate check keeps the earlier catalog.

1. Resolve the contracts and use `qa_autonomous.feature.releases.package`
   to bundle the operation registry, contracts and optional guides. The
   data-only format accepts relative HTTP paths on named services. Transport
   configuration, credentials, codecs and executable plugins stay with the host.
2. Keep the approved operation fingerprints and manifest and archive digests
   in an independent release store. Record the target, compatible versions,
   approval and generation. Never take authority from an uploaded archive.
3. Verify both digests, the target, compatibility and the approved definitions
   with `verify` before activation. Persist a `Pin` on each run. Reopen that
   exact snapshot on resume and recheck permissions before dispatch.
4. To roll back, activate the earlier verified bytes under a new generation
   for future runs. Refuse missing or revoked artifacts. Reconcile uncertain
   writes before planning further work.

Changes to the runtime, a plugin or an executable handler require an updated
installation. See the [release tests](../tests/autonomous/test_releases.py)
for deterministic packaging and rejected inputs.
