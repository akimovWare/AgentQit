# Decide the next QA stage from a verified journal

The experimental module `qa_autonomous.sdk.stages` has no I/O. The host
authenticates one run, verifies the current revision, checks completeness
and supplies current eligibility. Pass the original journal positions,
including rejected decisions as gaps in the sequence. Never invent a revision.

Run the [offline example](../examples/autonomous/stage_decisions.py) from a
checkout. It shows a single receipt covering two requirements, one turn of
decisions and a restart before the audit.

```sh
uv run --frozen --offline python examples/autonomous/stage_decisions.py
```

Use [Workflow](qa-workflow.md) when hosting an AgentQit feature audit
directly. Both paths use the same stage graph and planner checks.

## Python contract

All inputs are strict frozen messages. IDs use the SDK `Id` type. Orders are
positive integers. Turns and remaining budget are nonnegative integers.
Use keyword arguments. Omitted fields below have the indicated defaults.

- `Stage` is one of `sources`, `criteria`, `design`, `execute`, `explore`,
  `audit`, `report`.
- `Observation(kind, ref, check, revision, order, eligible, turn, role="context", stage=None, verifies=())`
  extends `sdk.basis.Basis`. Use `kind="fact"` with role `context`,
  `finding` or `verification`. Only a current eligible verification on a
  named check can satisfy that check. For a single receipt covering multiple
  requirements, pass their unique IDs in `verifies=("A", "B")`. When omitted,
  verification covers the named check. An explicit tuple replaces that default.
  `check` alone scopes the return and can be `None` with explicit targets.
  A planner cannot set `verifies`. Use `kind="question"` with the default
  role and `eligible=True` while open. A question becomes a return basis
  on the next turn. Set `stage="explore"` on discoveries made during exploration.
  This provenance survives loss of eligibility for a return.
  `check=None` means a stage-wide basis.
- `StageEvent(stage, status, revision, order, turn, reason, check=None, ref=None)`
  records an accepted decision. Status is `active`, `completed`, `skipped`,
  `reopened`, `resumed`, `needs_decision` or `facts_only`. A planner return
  needs a reference. A host resumption needs none. Completion may cite
  an observation. Only accepted decisions advance that stage's boundary.
- `Work(turn=0, active=None, sources_ready=False, criteria_ready=False,
  design_ready=False, unread_changes=(), design_gaps=(), required=(),
  audit_ready=False, no_target=False, pending_actions=())` describes the
  verified snapshot. The first three tuples contain IDs of unread changes,
  uncovered obligations and required
  checks respectively. `pending_actions` is a tuple of action IDs. Set
  `no_target` only for confirmed absence of a testable goal. An empty plan
  or missing material cannot establish that fact. `active` is a stage or `None`.
- `Proposal(stage, check, ref=None, action="select", reason=None)` is the
  only planner input. Actions are `select`, `complete`, `skip`, `revisit` and `needs_decision`.
  Use `Proposal.model_validate_json` for raw input. A skip needs a reason.
  A return needs a fresh reference. Audit and report belong to the host.
- `state = project(events, *, revision, budget, work=Work())` accepts an
  ordered iterable of `Observation | StageEvent`. Supply the current
  confirmed revision. A missing revision fails closed.
- `state.statuses` maps stages to their latest status or `pending`.
  `state.next()` returns `Step(stage, reason, targets=())`.
  `state.bases(stage, check)` returns a tuple of eligible reference IDs.
- `state.decide(proposals)` returns `Decisions(outcomes, priority, events, facts_only)`.
  `accepted` contains proposals. `rejected` contains
  `Refusal(proposal, reason)` in input order. `priority` is a return
  `Step` or `None`. `events` contains the accepted `StageEvent` values
  for the host to append. `state.propose(proposal)` handles a single input
  and returns the same result. Neither call changes the input journal.

## Example

```python
from qa_autonomous.sdk.stages import Observation, Proposal, StageEvent, Work, project

events = (
    StageEvent(stage="design", status="completed", revision="v3", order=1,
               turn=1, reason="Checks bound to the current requirements."),
    Observation(kind="fact", ref="receipt", check="hold", revision="v3",
                order=2, turn=2, eligible=True, role="verification"),
    Observation(kind="question", ref="risk", check="hold", revision="v3",
                order=3, turn=2, eligible=True),
)
work = Work(turn=3, active="explore", sources_ready=True, criteria_ready=True,
            design_ready=True, required=("hold",))
state = project(events, revision="v3", budget=4, work=work)
assert "risk" in state.bases("design", "hold")
choice = Proposal(stage="design", check="hold", action="revisit", ref="risk",
                  reason="Cover the second reader.")
result = state.propose(choice)
assert result.accepted == (choice,)
assert result.priority.stage == "design"
assert result.events[0].ref == "risk"
```

## Recording and resuming

- `state.start()` returns an `active` event on first entry and a `resumed`
  event for an automatic return. If the stage is already active,
  resume it without recording a second start (`None`).
  `state.finish(reason, *, ref=None, status="completed")` returns a
  `StageEvent` for the active stage when its obligations permit completion. A blocked completion
  raises `RuntimeFailure`. Reproject after appending accepted events.
- `result.outcomes` contains one `Proposal | Refusal` per input in the
  original order. After the first acceptance for a stage, another proposal
  for it in that batch is refused with `DUPLICATE_PROPOSAL`. A refusal
  never consumes a reference or a turn. Save the accepted events in order.
- Use `work.turn` for the host's current turn. Supply `work.active` when
  the stage is known from trusted state. Otherwise the latest active or
  reopened event supplies it. Set `audit_ready` only after a host review
  of the current coverage. A planner cannot finish review or reporting.

## One turn

Pass all planner proposals together to `decide`. One remaining turn admits
multiple decisions. With outstanding actions an ordinary completion is
blocked. A fresh fact or earlier open question can still return execution
to criteria or design. The first accepted return takes priority. Previous
competing acceptances become `SUPERSEDED_BY_REVISIT` refusals. Earlier refusals keep
their original positions and codes. Later competing choices cannot override
the return. Only persist the resulting events.

A justified exploration skip can accompany completion of execution. This
requires closed obligations and leaves the audit outstanding. A question
found while exploring routes back to execution. A remaining design gap gets
one automatic design return before audit. A host can supply `ref` to
`finish` for current evidence. Only host code can issue a system resumption.

If an active stage cannot establish its result, the host may record
`state.finish(reason, status="needs_decision")`. This is not completion.
A planner may request a report built only from the collected facts with
`Proposal(stage="report", action="skip", check=None, reason="Use the receipts.")`.
This omits only the generated summary. Test `"report" in result.facts_only` now and
`"report" in state.facts_only` on replay. The recorded `facts_only` choice never changes
coverage, stage status, audit requirements or the obligation to report.

## Trust and replay

Feed the complete sequence for one authenticated run in strictly increasing
order with nondecreasing turns through `work.turn`. Keep ineligible historical
observations with their original revision, order and scope. No event can
supply a missing snapshot revision. Include each receipt only once. The SDK
rejects duplicate references, an unknown cited receipt and a return without
an earlier boundary for its stage. Only current observations can discharge
obligations. A finding by itself never verifies a requirement.

A host must verify completeness against its own trusted storage. Gaps in
positions can represent unrelated records. A projection alone cannot detect
an omitted suffix. Append the resulting events atomically against the
same journal position or reproject if the journal has changed. Recompute
current eligibility and review readiness before resuming. Missing or
unsupported inputs require a new verified snapshot. No automatic migration
or journal write occurs.

A step is guidance. It grants no permissions and carries no business verdict.
At zero budget the host can report the outstanding work without a new call.

## Completion and optional summaries

- Use `Proposal(stage="audit", action="skip", check=None, reason="Use verified coverage.")`
  to omit only the generated coverage summary. Test `"audit" in result.facts_only`.
  Both `facts_only` values are immutable sets of stage names. An accepted
  summary choice never approves the audit. Only a host review followed by
  `finish` on the audit stage can record completion.
- A host-confirmed `no_target=True` with verified sources and no obligations
  permits an explicit `skip` of design or execution. Empty checks alone
  do not justify skipping.
- After an objection to the wording, record the actual `resumed` execution.
  A new justified exploration skip can reuse valid evidence and always
  requires another audit. An evidence challenge is different. Withdraw the
  disputed verification until a new admissible reading exists.
- At zero remaining calls, process a final completion or justified omission.
  Do not dispatch another selection or return. A planner can describe a gap
  with `action="needs_decision"` and a reason. Ending exploration without
  a discovery emits one `needs_decision` outcome. Neither supplies evidence.
- An open question blocks a new summary omission until resolved.

## Plan and advance one turn

Keep the single import path `qa_autonomous.sdk.stages`. The host supplies
`Work(has_plan=True, ...)` for a plan and `has_plan=False` for an investigation
without one. Having a plan and having a complete design are separate facts.

- `state.plan(proposals=()) -> Decisions` uses verified materials to settle
  sources, criteria and design. Unread changes stay open. Explicit reasons
  can establish inapplicability only with a verified absence of a target.
- `state.advance(decisions, finish=False, classify=False) -> Turn` accepts
  the result of `state.plan(...)` or `state.decide(...)` on this same
  snapshot. Pass `finish=True` for an explicit request to finish and
  `classify=True` for a final response with no more reads. Classification
  alone never closes an obligation. If no response arrived, do not advance.
- `Turn.events` is the complete ordered tuple to append once, including
  accepted decisions, local outcomes and the next stage entry. Do not append
  `decisions.events` separately. `Turn.next` is a `Step` with the reason and
  target IDs. `Turn.review_required` requests an independent host review.
  The audit has no read targets. Only an authenticated reviewer can approve
  current evidence. A turn carries no positive verdict.

```python
from qa_autonomous.sdk.stages import Observation, Work, project

work = Work(turn=2, active="execute", has_plan=True, sources_ready=True,
            criteria_ready=True, design_ready=True, required=("A", "B"))
receipt = Observation(kind="fact", role="verification", check="A", ref="receipt",
                      revision="v3", turn=2, order=1, eligible=True)
state = project((receipt,), revision="v3", budget=2, work=work)
turn = state.advance(state.decide(()))
assert (turn.next.stage, turn.next.targets) == ("execute", ("B",))
assert not turn.review_required
```

Use `Work(required=("A", "B"), blocked=("B",))` when B has no available
action. It remains unverified. Only A is selected for a read. Once A has
been checked, the remaining limitation can go to review without another
request for B. A pending action differs from a blocked check.

`Decisions` is local to the exact immutable state that created it. Passing
a batch from a different projection raises `STALE_DECISION`, even at the
same revision, position and turn. After a reload, reproject the verified
journal and evaluate the proposals again. Persist only the accepted
events from the returned turn.
