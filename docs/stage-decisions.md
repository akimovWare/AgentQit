# Decide a QA turn from a verified journal

Use `qa_autonomous.sdk.stages` if a host already owns the journal, access
policy and execution. For an AgentQit feature audit, use
[Workflow](qa-workflow.md). Both use the same stage selection, exploration
skip and planner target rules. Neither API performs the work it selects.

The SDK ships in the wheel. Run the [offline example](../examples/autonomous/stage_decisions.py)
from the root of the source distribution or checkout. It plans two checks,
verifies both from one receipt, handles proposals and resumes at independent
review. Omit `--offline` if uv needs to download dependencies first.

```sh
uv run --frozen --offline python examples/autonomous/stage_decisions.py
```

## Plan and advance one turn

Project one authenticated run at its confirmed revision. Call
`state.plan(proposals=())` to record verified planning material without
starting execution. It rejects selection or reopening of execution and
exploration with `STEP_NOT_AVAILABLE`. Submit those choices to the
turn API after persisting the plan. For a response, call
`state.advance(proposals=(), *, finish=False, classify=False)`.
Both accept only sequences of `Proposal`. Append the returned events
once in order, at the positions assigned by the host. Project again after
each append. Neither method accepts a prior decision batch.

```python
from qa_autonomous.sdk.stages import Observation, Work, project

work = Work(turn=1, has_plan=True, sources_ready=True, criteria_ready=True,
            design_ready=True, required=("A", "B"))
plan = project((), revision="v3", budget=3, work=work).plan()
state = project(plan.events, revision="v3", budget=3, work=work)
start = state.advance()
assert start.next.targets == ("A", "B")
journal = (*plan.events, *start.events)
receipt = Observation(kind="fact", role="verification", stage="execute",
                      check="A", ref="receipt", revision="v3", turn=2,
                      order=len(journal) + 1, eligible=True)
state = project((*journal, receipt), revision="v3", budget=2,
                work=work.model_copy(update={"turn": 2}))
turn = state.advance()
assert (turn.next.stage, turn.next.targets) == ("execute", ("B",))
assert not turn.review_required
```

- `plan` returns `Decisions(outcomes, priority, events, facts_only)`.
  `advance` returns `Turn` with the same fields plus `next` and
  `review_required`. Only `Turn.events` contains the complete sequence for
  that response, including the next stage entry.

- `Turn.next` is a `Step(stage, reason, targets)`. The host verifies
  authorization for each target. A decision grants no permissions.
- Use `finish=True` for an explicit request to conclude. Pending actions,
  open questions and unread changes prevent acceptance. A documented
  limitation can go to review without earning verification credit.
- Use `classify=True` on a last response when no more reads are allowed.
  Classification alone cannot finish the run. If a response never arrived,
  do not advance. The host can stop or retry within policy.
- An `audit` step has no read targets. `review_required=True` requests an
  independent review of a proposed conclusion. A summary or planner claim
  cannot approve it. Set `audit_ready=True` only after a host has checked
  the current evidence and the independent response. Complete the active
  audit with `state.finish(reason, ref=...)`. An SDK step carries no verdict.

## Where the rules live

| Start here | Responsibility |
| --- | --- |
| [Journal projection](../src/qa_autonomous/sdk/_stage_projection.py) | Validate the stream once and restore immutable facts, including per-check credit and pending rereads. |
| [`project` and `State`](../src/qa_autonomous/sdk/stages.py) | Use the restored facts to plan, evaluate proposals and select the next step. |
| [Stage contracts](../src/qa_autonomous/sdk/stage_contracts.py) | Immutable inputs and outputs, imported through `qa_autonomous.sdk.stages`. |
| [Basis selection](../src/qa_autonomous/sdk/basis.py) | Freshness, exact scope and duplicate references. |
| [Audit](../src/qa_autonomous/feature/audit.py) and [Workflow](../src/qa_autonomous/feature/workflow.py) | Bind feature evidence and host review to the shared selection rules. |
| [Turn tests](../tests/autonomous/test_stages.py) and [execution tests](../tests/autonomous/test_partial_sources.py) | Replay decisions and verify that one selected target produces one synthetic receipt. |

An accepted selection stays scoped to the requested check after a restart.
Once its verification arrives, the next pending check becomes selectable.
A return needs a receipt after the accepted decision. A refusal grants no read.
`Workflow` challenges the selected pass at the host's decision time.
`Audit.record` requires a new receipt observed strictly later, including
after a restart. In the stage API, the host checks observation time and
sets eligibility before projection. A late journal append cannot turn an
earlier observation into a fresh one. The SDK enforces event order and
withdraws the old check's credit on replay. A second requested read of
the same check while its verification is outstanding raises
`RECHECK_PENDING` in Workflow and returns a refusal in the stage SDK.
A refusal grants no read and preserves the new basis. A separate check
can still be read without closing the first obligation. A new exploratory finding can bring an open
question in the same scope back to execution. Keep its original position.
Unavailable material with no pending read yields `needs_decision`.
A design gap can coexist with a verified observation. Preserve the
observation while revisiting that gap after exploration.

## Which transitions to test in a host

The [SDK tests](../tests/autonomous/test_stages.py) exercise the public
`qa_autonomous.sdk.stages` import. Use the last column with `pytest -k`
to find representative cases. Keep host tests focused on the handoff.

| SDK guarantee | Host responsibility | Test filter |
| --- | --- | --- |
| All revisions advance the cursor and reserve references. Only current eligible readings earn credit. | Supply a complete, authenticated stream and check observation times. | `other_revisions or unconfirmed_observations` |
| Unread sources precede design. Completing design releases only unverified checks. | Update readiness after verifying materials. | `source_and_criteria_gaps` |
| A return supersedes competing choices and keeps refusals in proposal order. | Append the surviving events once at the expected position. | `planning_return or return_takes_priority or ordered_refusals` |
| Selection survives replay. A rejected selection grants no target. | Authorize and dispatch only the selected check. | `selected_check or refused_return` |
| A reread withdraws credit only for that check. A pending reread cannot be requested twice. | Bind a new receipt to the correct request and check freshness. | `requested_reread or pending_reread` |
| Open questions, blocked checks and missing sources constrain progress. | Restore the current obligations and evidence visibility. | `exploratory_question or unavailable_checks or planner_visibility` |
| A final response can record a limitation. Omitting a summary leaves audit mandatory. | Perform independent review and persist its result. | `last_classification or audit_summary or reviewed_limitation` |

The [synthetic execution tests](../tests/autonomous/test_partial_sources.py)
also count reads across reloads. A host still needs to test its own
storage, retries and transport effects.

## Verified inputs

The input messages are strict and frozen. Use keyword arguments. IDs use
the SDK `Id` type. Orders are positive integers. Turns and budgets are
nonnegative integers.

| Input | Meaning |
| --- | --- |
| `project(events, *, revision, budget, work=Work())` | Ordered observations and accepted stage events. The budget counts remaining calls. One response can contain multiple decisions. At zero, a final response can record outcomes but cannot request another return. |
| `Work(turn=0, active=None)` | Current turn and optional known stage. The journal supplies stage entries, returns, outcomes and boundaries. |
| `sources_ready=False`, `criteria_ready=False`, `has_plan=True`, `design_ready=False` | Verified material. Use `has_plan=False` for a task without a plan. Unread changes keep sources open while confirmed criteria and design can stand. Open execution questions do not erase verified planning material. |
| `unread_changes=()`, `design_gaps=()`, `required=()`, `blocked=()`, `pending_actions=()` | Tuples of change, gap, check, blocked check and action IDs. A blocked check belongs to `required`. It remains unverified and has no available action. For `required=("A", "B"), blocked=("B",)` only A is actionable. |
| `visible_refs=None` | References disclosed to this planner. Use a tuple of IDs to limit return proposals or `()` to hide every basis. The complete journal still determines verification and review. |
| `no_target=False`, `audit_ready=False` | A verified absence of a testable goal and the result of host review. Missing materials and an empty plan cannot establish absence. |
| `Observation(kind, ref, check, revision, order, eligible, turn, role="context", stage=None, verifies=())` | A typed extension of `sdk.basis.Basis`. Supply the original position, turn, scope, provenance and current eligibility. |
| `StageEvent(stage, status, revision, order, turn, reason, check=None, ref=None)` | An accepted decision. Status is `active`, `completed`, `skipped`, `reopened`, `resumed`, `needs_decision` or `facts_only`. Completion can cite a receipt. |

Use `kind="fact"` with role `context`, `finding` or `verification`. Only a
current eligible verification can satisfy a check. A receipt normally
verifies its `check`. To cover several requirements once, set
`verifies=("A", "B")`. This replaces the default coverage. The original
`check` still limits returns to that exact scope. `None` matches only
another stage-wide scope.

Use `kind="question"` with the default role and `eligible=True` while open.
A question can justify a return on the next turn. Set `stage="explore"`
for discoveries made during exploration. A new question takes precedence
over waiting for another response. The exploration outcome cites it,
execution resumes and the host can supply an answer. After resumption
only discoveries since that stage entry count. An empty response keeps
exploration open. Explicitly finishing without a discovery records
`needs_decision`. A remaining design gap gets one automatic return before
audit. Tasks without a plan can proceed directly to the coverage check.

## Planner choices and replay

Only `Proposal(stage, check, ref=None, action="select", reason=None, ref_kind=None)`
crosses the model boundary. Use `Proposal.model_validate_json` on raw input.
Stages are `sources`, `criteria`, `design`, `execute`, `explore`, `audit` and
`report`. The available actions are `select`, `complete`, `needs_decision`,
`skip` and `revisit`. For one choice, call
`state.advance((proposal,))`.

`Decisions.outcomes` keeps a proposal or a `Refusal(proposal, reason)` at
each input position. `accepted` and `rejected` provide filtered views.
The first justified return sets `priority`. Competing earlier choices
receive `SUPERSEDED_BY_REVISIT`. Earlier refusals and independent summary
choices survive. Another proposal for an accepted stage receives
`DUPLICATE_PROPOSAL`. A rejection consumes no basis.

A skip needs a reason. Confirmed criteria permit omitting a redundant
criteria pass. Confirmed absence of a goal can justify skipping design
or execution. Skipping exploration requires current coverage and closed
obligations. The audit remains mandatory.

```python
from qa_autonomous.sdk.stages import Proposal

brief = Proposal(stage="report", action="skip", check=None, reason="Use the receipts.")
result = state.advance((brief,))
assert "report" in result.facts_only
```

Use `stage="audit"` to omit the generated coverage summary independently.
An open question blocks a new summary omission. The immutable
`facts_only` sets on the result and reloaded state control presentation
only. A report is still required.

For host-controlled work, inspect `state.statuses`, `state.next()` or
`state.bases(stage, check)`. Use `state.start()` for an initial entry or
automatic resumption without a model reference. It returns `None` for an
already active stage. Use `state.finish(reason, ref=None, status="completed")`
or `status="needs_decision"` for a limitation. An objection to wording
can resume execution with the same receipt. An evidence challenge requires
withdrawing that verification until a new admissible reading exists.
A renewed exploration skip still requires fresh review.

## Compact reasons

Hosts that exchange short reason codes can use
`Proposal.from_reason(stage, reason, ref=None, *, check=None, ref_kind=None)`.
It creates an ordinary proposal for `plan` or `advance`. The current state
still decides whether the proposal is available. Import `SkipReason`,
`GapReason`, `ReturnReason` and `skip_reason` from `qa_autonomous.sdk.stages`.
Use `typing.get_args` on a reason type to list its codes.

| Reason | Requested action |
| --- | --- |
| `artifacts` | `complete` |
| `unavailable`, `needs_answer`, `not_checked` | `needs_decision` |
| `new_fact`, `new_question` | `revisit` with the matching observation kind |
| `skip_reason(stage)` | `skip`, subject to the existing omission rules |

Use the host's verified observation to supply the reference and its kind.
This request revisits execution after a new observation on a previously
visited check.

```python
request = Proposal.from_reason("execute", "new_fact", receipt.ref,
                               check=receipt.check, ref_kind=receipt.kind)
turn = state.advance((request,))
```

An unknown code or a non-null `ref_kind` on any other action raises
`ValueError`. A known skip code for the wrong stage
produces a skip without a reason, so the turn can return `SKIP_REASON_REQUIRED`
in proposal order. A missing or mismatched kind leaves the return without
a reference. Even a matching declaration must agree with the observation in
the journal. The SDK preserves `ref_kind` on typed returns across serialization
and checks it again during replay. Ordinary proposals without `ref_kind`
keep their free-form reasons, even when the text happens to match a code.

## Store one decision per journal entry

In memory, pass the accepted `StageEvent` objects directly to `project`.
When the journal owns positions, store `event.payload()` once alongside
the host's metadata. It contains the original decision, revision, turn and
any reference. Render human-readable summaries from that decision.
Recover the event with `StageEvent.from_payload(payload, order=position)`
using its actual positive position in the authenticated stream. Other host
entries can leave gaps. An embedded `order` is rejected even if it matches.
Keep refusals in proposal order, outside the stream of accepted decisions.

The [offline example](../examples/autonomous/stage_decisions.py) stores a
batch and resumes from its positions. A host must check the run and revision
against its own records, keep event order and reject duplicate keys when
decoding its journal. Supply facts and questions as `Observation` objects
with their current eligibility. A withdrawn basis still explains an earlier
return. Removing the cited observation breaks replay.

## Trust boundary

Pass all references, including those outside the model's current window.
Keep verified readings eligible even when hidden from the planner. Use
`Work(visible_refs=("visible-receipt",))` to limit the disclosed references.
Mark stale or withdrawn evidence ineligible while preserving its original
revision, scope, order and turn. A return to execution requires a named
check. A review of unavailable materials records a limitation that remains
visible on the report. The SDK rejects a missing revision,
disordered events, duplicate receipts, an unknown cited reference or a
return without an earlier boundary for that stage. A projection cannot
detect an omitted suffix. The host verifies completeness and atomically
appends events only against the same journal position.

After a reload or concurrent change, project the authenticated history
again. Only raw proposals can enter a turn. A decision batch, serialized
approval or fabricated stage event raises `INVALID_PROPOSAL`. Even a
previously accepted proposal is checked against the new state.
