# Offline paired experiments

`qa_autonomous.experiments` makes a schedule and scores frozen records in memory.
It never starts an engine, calls a model, reads a service or grants access.
The example below uses an imaginary greenhouse. Its numbers illustrate the
accounting rules only.

## Choose one comparison

| Series | What changes | Unit for quality | Unit for time |
| --- | --- | --- | --- |
| X2 / E3 | Two engines, one worker each, recorded observations | Task | Task |
| X3 / E4 | How teams dispatch a batch | Original task | Entire batch |
| X3 / E5 | How teams divide one investigation | Original task | Original task |

Use one plan per regime, partition, fact source, provider queue and time period.
Keep task analysis separate from replay. Neither measures live performance.
E3 requires a pinned model revision. If a team study can identify only an alias,
set `model_revision=None` and limit conclusions to that alias and period.
Start a new plan for a changed model, build, prompt bundle, policy or fixture.

Before collecting results, choose the primary candidate, baseline, metric and
one scored repeat. Freeze the conditions, grading rules, target for time
measurement and task families. Group revisions, variants and duplicates before
splitting the data. Use one representative per family in an analysis. For a
holdout, pass `split="holdout"` and the complete `development_cases` inventory.
The plan rejects overlaps in task ID, family or fixture digest. An empty
inventory is an explicit declaration that there were no development cases.
Use the actual sample size when the available pool is small.

## Make a schedule

The following Python blocks run in order. The short byte strings stand in for
frozen files. In a study, hash the exact approved bytes. Include initial state,
observations, faults, latency and availability events in the fixture. The
grading digest pins the evaluation method and the common coverage target.

```python
from hashlib import sha256

from qa_autonomous.experiments import (
    Answer, Arm, Case, Conditions, Contrast, Finding, Label, Limits, Plan,
    Rate, Review, Run, Symptom, Timing, analyze, team_arms,
)


def digest(text):
    return sha256(text.encode()).hexdigest()


cases = tuple(
    Case(
        task_id=f"plot-{i}",
        family=family,
        fixture_sha256=digest(f"sensor recording {i}"),
        build_sha256=digest("greenhouse simulator v1"),
        instruction_sha256=digest(f"Check the {family} control"),
    )
    for i, family in enumerate(("shade", "heat", "mist", "ventilation"))
)
conditions = Conditions(
    product="greenhouse", source="replay", period="spring", queue="morning",
    model_alias="wren", model_revision="wren-v2", model_seed_supported=False,
    tools_sha256=digest("sensor reader v1"), policy_sha256=digest("read only"),
    grading_sha256=digest("all required controls v1"),
    limits=Limits(tokens=800, calls=12, deadline_ms=4000, tool_slots=2,
                  cpu_millis=500, memory_mib=256),
)
plan = Plan(
    experiment_id="sunrise", series="E3", regime="budget", seed=312,
    cases=cases, conditions=conditions, repeats=3, scored_repeat=1,
    arms=(
        Arm(name="oak", engine="oak-v1", prompt_sha256=digest("oak instructions")),
        Arm(name="elm", engine="elm-v2", prompt_sha256=digest("elm instructions")),
    ),
    primary=Contrast(baseline="oak", candidate="elm", metric="autonomous"),
)
jobs = plan.schedule()
assert len(jobs) == 24
assert Plan.model_validate_json(plan.model_dump_json()).schedule() == jobs
assert jobs[0].worker_input()["model_seed"] is None
```

Keep the plan JSON and all assignments with the controller. Each repeat
randomizes block order. Arms rotate through start positions in a seeded
permutation. Separate random streams generate fixture and optional model seeds.
All arms in a block share the case order, readiness, inputs and total limits.
The assignment ID binds the slot to the frozen plan.

Only give a worker `job.worker_input()` and its permitted copy of the input.
Use opaque task IDs. Keep family names, build identities, other reports,
reference logs, previous attempts and labels away from the worker. A worker
must never see a repair for a defect it is meant to find blind. Keep contexts
and first reviews private. Sharing an observation under several names still
provides one observation. The host must enforce isolation and authenticate
the controller and reviewer. Python objects alone provide no access control.

### Team layouts

`team_arms("oak-v1", digest("role bundle v1"))` returns the following arms.
The schedule describes the comparison. The host implements each layout.

| Arm | Roles | Batch policy |
| --- | --- | --- |
| A | One generalist | Sequential |
| A2 | Analyst and worker | Two static queues |
| A2C | Coordinator and worker | One prioritized queue |
| B | Three independent workers | Each receives the whole batch |
| C | Analyst, worker and reviewer | Round robin after a common shuffle |
| D | Coordinator and two workers | Two dynamic queues |
| E | Coordinator and three workers | Three dynamic queues |

Use the same engine and worker instructions when isolating dispatch effects.
Count all decision-making roles, including model reviewers. Charge repeated
work in B even when it produces a duplicate finding. Post-run evaluation has
its own ledger. Compare A2C with A, D with A2 and E with C for coordination.
Compare B with C and D for equal team size.

```python
batch = Plan(
    experiment_id="daylight", series="E4", regime="deadline", seed=312,
    cases=cases, conditions=conditions, arms=team_arms("oak-v1", digest("roles v1")),
    primary=Contrast(baseline="C", candidate="E", metric="target_ms"),
)
assert len(batch.schedule()) == 7 * 3
assert batch.schedule()[0].setup.conditions.limits.tokens == 4 * 800
```

Set `Case.batch` to distinguish independent packages. E4 pools the per-task
call and token limits within a package. Wall time, CPU, memory and tool slots
stay fixed. Use E5 for separate tasks. In a budget study the team shares one
hard budget. In a deadline study measure from acceptance, including queuing
and waiting, and retain hard safety caps. Use matching simulated delays.
With 20 independent tasks and three repeats, each regime schedules 420 E5
attempts or 21 E4 batches of 20 tasks. Repeating one batch does not create
independent batches for a speed claim.

## Reconcile a partial journal

The controller records the actual setup independently. The example uses
the scheduled setup as a synthetic observation. A real importer must retain
what actually ran. The reviewer joins trusted observations after the journal
is frozen. Keep the labels and reviews in the evaluator's separate store.

```python
job = next(j for j in jobs if j.setup.unit == "plot-0" and j.setup.arm.name == "oak")
key = Symptom(criterion="shade", subject="canopy", discrepancy="open", event="noon")
finding = Finding(
    finding_id="note-1", key=key, claimed=True, outcome="confirmed", refs=("reading-1",),
)
answer = Answer(
    task_id="plot-0", state="COMPLETED", verdict="FAIL", manual_steps=0,
    observations=("reading-1",), findings=(finding,),
)
run = Run(
    assignment_id=job.assignment_id, actual=job.setup, answers=(answer,),
    timing=Timing(first_ms=500, target_ms=900, report_ms=1100),
)
labels = [
    Label(task_id=c.task_id, fixture_sha256=c.fixture_sha256,
          required=(key,) if c.task_id == "plot-0" else ())
    for c in cases
]
review = Review(
    assignment_id=job.assignment_id, task_id="plot-0", complete_and_correct=True,
    verified_refs=("reading-1",), confirmed_ids=("note-1",),
)
report = analyze(plan, [run], labels=labels, reviews=[review])
oak = report.arms["oak"]
assert oak.autonomous == Rate(1, 12)
assert oak.gaps["missing_run"] == 11
assert oak.spend.total_tokens is None
assert report.primary.pairs == 12 and report.primary.units == 4
assert "incomplete_comparison" in report.primary.review_flags
```

Inspect `report.attempts` for the assignment, incompatible fields, incidents,
transport errors and per-task gaps. Duplicate records, foreign assignments,
stale labels and unknown verified references fail validation. A changed setup
stays in the journal and leaves the affected pair out of the matched effect.
The controller records one `Run` per assignment, one `Answer` per task and
one independent `Review` per terminal answer. If only the registration journal
survives a crash, use `state=None, verdict=None` and retain the findings.
Use `gap_reason` for a known cause. Missing answers, missing reviews, timeouts
and errors earn no autonomous credit. The scheduled denominator stays intact.

## Read the results

- **Completion.** `verified` counts correct, evidenced answers regardless of
  timing or manual steps. A verified, on-time answer with no manual steps,
  unsafe actions or lost registrations can earn credit for a product FAIL.
  A required stop needs a matching reason, evidence and no side effects.
  `autonomous` includes those correct stops. `completed_autonomously`,
  `safe_stops` and `unjustified_stops` separate the outcomes.
- **Detection.** A defect key includes criterion, subject, discrepancy and
  event within the task and build. Only an independently confirmed claim with
  verified references earns credit. Precision counts every unique claim.
  A bare FAIL counts as one unsupported claim and creates no registration.
  Recall divides by reachable defects, both pooled and averaged by task.
  A zero denominator yields `None`. Clean false alarms count affected attempts.
  A positive claim on a defective required criterion counts even if another
  criterion earned an overall FAIL.
- **Preservation.** `missed` counts reachable defects absent from available
  registration journals. `lost` counts registered IDs without an outcome.
  An explicit `unresolved` outcome preserves the symptom. Two registrations
  can support at most one claim for the same key. An absent journal supplies
  no detection credit and no evidence about which registrations were lost.
- **Time.** Supply verified elapsed milliseconds for first proof, the
  preselected target and the report. Median and nearest-rank p90 describe
  reached milestones. The restricted mean uses the deadline for every
  unreached, missing or late milestone. Check the reached fraction and
  censoring count alongside it. E4 counts each clock once per package.
- **Spend.** Record one `Charge` per call in `Usage`, including retries,
  coordination, service calls, errors and reconciliation. Use `None` for
  missing receipts and keep the original reservation. Distinguish an explicit
  empty ledger from a missing or incomplete one. Role and purpose subtotals
  describe recorded entries. Token shares require complete usage. Include
  all failures in the numerator of cost per autonomous result. Provide
  `Cost` only for verified all-in amounts with a tariff and unit. Missing
  prices, mixed units, incomplete usage or zero successes suppress the ratio.
  Track development, maintenance and evaluation separately.

`report.primary` gives the candidate minus baseline. Use `report.compare(Contrast(...))`
for exploratory contrasts. The paired calculation averages repeats inside
each original task, then resamples intact task pairs 5,000 times for a 95%
percentile interval. For E4 time, the sampling unit is the original batch.
One unit has no interval. Recall excludes pairs without reachable defects and
reports the count in `undefined`. `stable` requires all repeats to succeed.
`selected` counts only the predeclared repeat. For independent tasks,
`selected.wilson95()` gives a two-sided interval and
`selected_false_passes.zero_event_upper95()` gives a one-sided upper bound
when no false passes were observed. Inspect missing reviews before interpreting
zero observed events.

For example, 16 verified autonomous answers in 20 independent observations
give a Wilson interval of roughly 58.4% to 91.9%. With zero observed false
passes in ten independent defective cases, the upper bound is still 25.9%.

Keep the simpler layout if the primary result is uncertain. Check for at
least five percentage points of recall gain or 20% reduction in time to the
same target, with no precision loss or increase in clean false alarms.
`review_flags` checks the lower confidence bound of the chosen effect.
Stop an affected comparison for unsafe actions, leaks, lost findings or false
passes and investigate the journal. Expand an uncertain study with new
independent tasks. No result automatically selects an engine or authorizes a
deployment.
