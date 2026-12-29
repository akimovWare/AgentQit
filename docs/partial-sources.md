# Observe one check while another source is unavailable

A host can identify a missing input in an otherwise verified `qa.feature/v1`
snapshot. Use this only when the host knows the complete source list and the
exact dependencies of each independent objective. Keep `incomplete=True` for
a truncated or uncertain snapshot. That flag still blocks every execution.

## Run the offline example

From a checkout with the development dependencies installed, run the
[partial counter example](../examples/autonomous/partial_sources.py) and its companion test.

```sh
uv run --offline --frozen python examples/autonomous/partial_sources.py
uv run --offline --frozen pytest -q tests/autonomous/test_partial_sources.py
```

The example uses [Workflow](qa-workflow.md) to keep the first reading as
the contract returns. The [cycle test](../tests/autonomous/test_partial_sources.py)
also exercises a separate exploratory reading. Both use the
[ticket counter](../examples/autonomous/feature_cycle.py), a real
`FeatureAgent`, its executor and a temporary journal. The empty counter
returns `False` once. The host investigates a different counter, audits the
two records and returns to design for source `b`. After recovery only the
released seat needs a reading. The test verifies all three record digests.

## Declare dependencies in the host snapshot

```python
from qa_autonomous.sdk.design import Factor, Objective, Source

rule = Source(ref="rule", revision="r3", kind="requirement", excerpt="Offer available seats.")
change = Source(ref="change", revision="c8", kind="change", excerpt="Cache previews.")
missing = Source(ref="b", revision="r4", kind="contract", excerpt="", unavailable="offline")
common = (("rule", "r3"), ("change", "c8"))
zero = Factor(name="seats", location="state", levels=(0,))
one = Factor(name="seats", location="state", levels=(1,))
empty = Objective(name="empty", source="rule", capability="empty", factors=(zero,), source_pins=common)
released = Objective(name="released", source="rule", capability="released", factors=(one,),
                     source_pins=(*common, ("b", "r4")))
```

- The trusted snapshot reader verifies access and content. For unavailable
  material, supply the expected reference and revision, an empty excerpt and a
  safe host reason code. Whitespace alone cannot restore a source.
  Keep stale text out of the snapshot. A designer sees
  only the marker for that input and cannot use it to ground an expectation.
- Each nonempty `source_pins` list names every required input, including the
  objective's acceptance source and at least one change. References must be
  unique and revisions must match exactly. In JSON use arrays of two strings.
  A missing or empty list requires the full snapshot. In a mixed plan,
  confirm every source for that objective. An unavailable source blocks
  the unassigned objective. Keep check-to-check dependencies in `prerequisites`.
- Only host objectives define these lists. A proposed scenario can name an
  objective through its vector. It cannot narrow the pins or grant access.
  Read raw feature JSON using `Feature.model_validate_json` to reject repeated
  keys. Old documents omit both optional fields and preserve their fingerprints.
  Older readers reject documents containing the new fields.

## Keep confirmation separate from the assignment

The host verifies the current revisions and supplies the same `pins` mapping
to `from_feature` and execution. Never derive confirmation from a proposed
plan or copy the required pairs as proof. Keep these Python calls in trusted
host code. A mapping correlates revisions and cannot authenticate the caller.
The host remains responsible for access, the operation and lease, and journal
verification. A workflow proposal carries no pins or permission.

`FeatureAgent.execute`, `FeatureAgent.run` and direct `Executor.run` accept
the keyword `pins=`. For any selected objective with explicit assignments,
missing or mismatched confirmation raises `UNVERIFIED_SOURCE` before the
executor contacts the host. This applies to full runs too. The audit checks
the whole snapshot before proposing work. Execution checks each selected
binding. A successful read alone cannot establish coverage.

## Follow the existing audit

1. Call `task = await agent.inspect(key)`. Pass the original task to
   `from_feature` with independently verified revisions (here
   `pins={"rule": "r3", "change": "c8"}`), run, build and assigned subjects.
   Missing confirmation for available required inputs stops the audit at
   `sources`. A globally incomplete snapshot or an unverified binding cannot
   authorize an independent read.
2. On `step = audit.next(now)` with stage `execute`, use
   `await agent.execute(audit.run, task, observe=step.targets, pins=pins)`. The agent
   rechecks the inspected task, source snapshot and inventory. The executor
   rejects a mixed selection containing a blocked check before any read.
   Selected reads require ready fixtures and disable write transitions.
   Without `observe`, outstanding gaps prevent the full run.
3. Use [collect and the host journal verifier](feature-audit.md#connect-existing-hosts).
   A successful observation has its own evidence window. The report lists
   `unavailable_source` for `b`, its revision and the host reason. Overall
   success remains blocked. Use a fresh independent observation for
   exploration or stop with an explanation. A skip requires complete coverage.
4. After `audit.review(now)` returns to design, verify the restored source,
   inspect again and build a new audit with the additional pin. Use
   `audit = audit.revised(new_plan)` and follow `audit.next(now)`. Dropping
   the source cannot resolve the gap. If `r5` arrives instead of `r4`, the
   host must review and update the affected assignment and independent pin
   before accepting the new revision.

Evidence for an explicitly scoped check binds the actual pinned content,
criterion, vector, factor locations, operation definition, subject, run,
task, feature revision and build. Moving a factor between fixture state and
operation input changes the binding even if the value stays the same.
Adding a level or an unrelated objective leaves existing vectors intact.
Changed bindings retire prior facts while keeping journal history.
Without explicit dependencies, the evidence covers every source, including
additional contracts. Changing their content or revisions invalidates that
evidence. Removing an explicit assignment also requires new evidence.
A previously confirmed input cannot disappear silently within a feature
revision. Mark it unavailable or review the change of scope.
Use a new feature revision when the oracle changes outside those inputs.
Changing the feature revision or build invalidates evidence across the task.
Use `Workflow.update` for equivalent repeats and independent review.
Keep the same pinned runtime throughout a run.
