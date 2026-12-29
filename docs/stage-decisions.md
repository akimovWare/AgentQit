# Decide the next QA stage from a verified journal

The experimental module `qa_autonomous.sdk.stages` has no I/O. The host
authenticates one run, verifies the current revision, checks completeness
and supplies current eligibility. Pass the original journal positions,
including rejected decisions as gaps in the sequence. Never invent a revision.

## Python contract

All inputs are strict frozen messages. IDs use the SDK `Id` type. Orders are
positive integers. Turns and remaining budget are nonnegative integers.
Use keyword arguments. Omitted fields below have the indicated defaults.

- `Stage` is one of `sources`, `criteria`, `design`, `execute`, `explore`,
  `audit`, `report`.
- `Observation(kind, ref, check, revision, order, eligible, turn, role="context")`
  extends `sdk.basis.Basis`. Use `kind="fact"` with role `context`,
  `finding` or `verification`. Only a current eligible verification on a
  named check can satisfy that check. Use `kind="question"` with the default
  role and `eligible=True` while open. A question becomes a return basis
  on the next turn. `check=None` means a stage-wide basis.
- `StageEvent(stage, status, revision, order, turn, reason, check=None, ref=None)`
  records an accepted decision. Status is `active`, `completed`, `skipped`
  or `reopened`. Only accepted decisions advance that stage's boundary.
- `Work(turn=0, active=None, sources_ready=False, criteria_ready=False,
  design_ready=False, unread_changes=(), design_gaps=(), required=(),
  audit_ready=False)` describes the host's verified snapshot. The three
  tuples contain IDs of unread changes, uncovered obligations and required
  checks respectively. `active` is a stage or `None`.
- `Proposal(stage, check, ref=None, action="select", reason=None)` is the
  only planner input. Actions are `select`, `complete`, `skip`, `revisit`.
  Use `Proposal.model_validate_json` for raw input. A skip needs a reason.
  A return needs a fresh reference. Audit and report belong to the host.
- `state = project(events, *, revision, budget, work=Work())` accepts an
  ordered iterable of `Observation | StageEvent`. Supply the current
  confirmed revision. A missing revision fails closed.
- `state.statuses` maps stages to their latest status or `pending`.
  `state.next()` returns `Step(stage, reason, targets=())`.
  `state.bases(stage, check)` returns a tuple of eligible reference IDs.
- `state.decide(proposals)` returns `Decisions(accepted, rejected, priority, events)`.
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

- `state.start()` returns the next active `StageEvent`. If the stage is
  already active, resume it without recording a second start (`None`).
  `state.finish(reason)` returns a completed `StageEvent` for the active
  stage when the host's obligations permit completion. A blocked completion
  raises `RuntimeFailure`. Reproject after appending accepted events.
- `result.outcomes` contains one `Proposal | Refusal` per input in the
  original order. After the first acceptance for a stage, another proposal
  for it in that batch is refused with `DUPLICATE_PROPOSAL`. A refusal
  never consumes a reference or a turn. Save the accepted events in order.
- Use `work.turn` for the host's current turn. Supply `work.active` when
  the stage is known from trusted state. Otherwise the latest active or
  reopened event supplies it. Set `audit_ready` only after a host review
  of the current coverage. A planner cannot finish review or reporting.
