# Propose a next step and request independent review

The experimental Python module `qa_autonomous.feature.workflow` uses the
[feature audit](feature-audit.md) for grounding, coverage, prerequisites,
challenges and verdicts. The host still controls the clock, source pins,
journal, permissions and execution. There is no background loop.

For a complete SQLite-backed host, see the [prepared cycle](prepared-cycle.md).

Run the [offline example](../examples/autonomous/review_cycle.py) from a checkout.

```sh
uv run --frozen --offline python examples/autonomous/review_cycle.py
```

The example reads two synthetic ticket counters through `FeatureAgent` and
verifies the receipts with `collect`. It declines an old reference, registers
a question and investigates it. A local reviewer challenges the first
counter. After a restart only that counter is read again. The second review
can approve the new snapshot. The temporary journal is removed on exit.

For a [partially available snapshot](partial-sources.md), the host passes
verified `pins=` to both planning and execution. See the
[recovery example](../examples/autonomous/partial_sources.py) for how
`Workflow.update` preserves an independent observation across revisions.

## Follow the existing graph

Start with an authenticated `Audit`, for example from `from_feature` or
`from_run`. Save the returned immutable state after each accepted decision.
Pass only a `Proposal` across the planner boundary. A proposal may select
a ready target or request a justified return. It carries no operation,
permission, event order or verdict. Use `Proposal.model_validate_json` for
wire input. A refused choice raises `RuntimeFailure` with a reason code
and leaves the previous state intact.

The following example assumes a complete design with two observations,
a justified skip and an authenticated context event from the same run.

```python
from qa_autonomous.sdk.basis import Basis
from qa_autonomous.feature.workflow import Proposal, Workflow

flow = Workflow(audit=skipped, budget=8, independent=True)
event = Basis(kind="fact", ref="F", check=None, revision=skipped.revision,
              order=3, eligible=True)
flow = flow.context(event)
flow, step = flow.propose(Proposal(stage="explore", check=None, ref="F"), now)
assert step.targets == ()
assert flow.report(now).verdict == "INCONCLUSIVE"
assert flow.bases(None, now) == ()
assert flow.bases(None, now, stage="design") == ("F",)
```

Use `flow.next(now)` for the default direction. It follows `Audit.next` and
performs the local `Audit.review` at audit time. Apply the returned step
through the host, then pass the trusted continuation to
`flow.update(updated_audit, now)`. This accepts results of `collect`,
`Audit.revised`, `Audit.explore`, `Audit.record`, `Audit.challenge` and
`Audit.skip_exploration`. Keep the original plan and journal.
A stage-wide return with empty targets grants no read access.
Execution returns require a named check. A return to a passing check
uses `Audit.challenge` on its current receipt. Persist the returned
workflow, including its selection and challenge time. A new receipt
observed at or before that time cannot discharge the request.
Independent checks keep their credit. Repeating an accepted exploration
selection after a restart requires a fresh basis.

Each accepted proposal spends one unit of the host's proposal budget.
At zero, `next` selects the report and `report` records `BUDGET_EXHAUSTED`.
Enforce separate call, deadline and execution limits in the host, including
limits on rejected proposals. Persist `flow.model_dump_json()` in trusted
storage and use `Workflow.model_validate_json(saved)` to continue. Loading
only the underlying audit loses the decision positions and review policy.

## Decide from an existing journal

Use the [stage decision API](stage-decisions.md) when the host already
stores its own observations and decisions. Supply authenticated events and
current obligations to `project`. The SDK selects the next step, checks a
whole turn of proposals and returns the events to append. The
[example](../examples/autonomous/stage_decisions.py) includes a restart
before mandatory audit. `Audit` and `Workflow` use the same stage selection,
exploration skip and proposal rules.

## Choose a fresh basis

For an existing host journal, import the selector directly from the SDK.
It requires no feature workflow, adapter or model. The same names remain
available from `qa_autonomous.feature.workflow`.

```python
from qa_autonomous.sdk.basis import Basis, fresh_bases, fresh_basis

event = Basis(kind="fact", ref="F", check=None, revision="v1", order=3, eligible=True)

selection = dict(check=None, revision=event.revision, after=2)
assert fresh_basis("F", (event,), **selection)
assert fresh_bases((event,), **selection) == ("F",)
assert not fresh_basis("F", (event,), used=("F",), **selection)
```

Supply the authoritative order and current eligibility for each reference.
Only the host can attest to an admissible fact or an open question. Pass
the original positions, including any duplicate references. A reference
must occur once, match both scope and revision, and follow the last
accepted decision for this stage. `None` matches only `None`. With
`after=None` there is no previous decision to revisit. First visits follow
the graph. Use a separate `after` and optional `used` for each stage.

The workflow derives observation positions from `Audit.facts`. It counts
a newly admitted question as one event and accepts authenticated context
positions above `flow.position`. Feed events in order. A preexisting
design or completed exploration starts at the supplied audit's boundary.
A new receipt for the same current, uncontested pass retains the original
decision and adds history. A changed binding, expiry, expectation, actual
value, status, reason or prerequisite outcome requires reassessment.
Only journal references and `observed_at` may differ on an equivalent pass.
Moving `valid_until` in either direction invalidates approval, even when the
duration stays the same. A repeat cannot extend the prior approval.

Call `flow = flow.discover("A", question, now)` to register a new risk on A,
or use `None` for a general question. The text appears in `report.questions`
without an observation. Select its reference from `flow.bases("A", now)`.
Rephrasing case or whitespace cannot renew a question. To answer it, use
the exact registered text with a new verified exploratory observation on
the applicable check. Another question or an inconclusive reading leaves
the risk open. The host determines whether an observation addresses a
general question.

An unresolved optional probe stays attached to its check. A proposal to
revisit design or exploration cannot switch to another check and erase
that dispute. A fresh confirmed failure can answer a reproduction question
even when coverage retains the first failure. Both records remain in
history and the mandatory failure still determines the verdict.

## Require a second opinion

Set `independent=True` at creation to withhold completion before any call.
A host can inject an async adapter for a person, a local rule or a model.
It receives the current pending `Report` and must explicitly correlate its
answer to that screen.

```python
from qa_autonomous.feature.workflow import Review
from qa_autonomous.sdk.messages import digest

async def reviewer(screen):
    if await host_confirms(screen):
        return Review(snapshot=digest(screen), decision="approve")
    return None

flow = await flow.review(reviewer, clock=clock, timeout=30)
report = flow.report(clock())
```

An `Objection(check="A", ref="a1", reason="Cached read")` as the decision
calls `Audit.challenge`. Use a later observation with a new reference,
follow the graph and review again. Independent checks keep their evidence.
A direct objection to an optional check also requires a fresh observation
before independent sign-off. Its target stays optional in the original audit.
Timeout, unavailable or stale answers leave `REVIEW_INCOMPLETE` and
`INCONCLUSIVE`. A confirmed mandatory failure retains `FAIL`. The host checks a monotonic deadline even if the
reviewer blocks the event loop or suppresses cancellation. Late answers
cannot approve a report. A blocking callback can still delay return.
Approval cannot change coverage or authorize execution.

Use the workflow report for completion. Authenticate the reviewer and
serialize updates per run. Discard a response if another writer superseded
the submitted state. A digest only correlates the response. Existing hosts
can continue using `Audit` directly without an external reviewer.
