# Choosing the next QA step

Run the [ticket counter](../examples/autonomous/feature_cycle.py) from a checkout.
It uses the installed Python package, a temporary AgentQit journal and synthetic
seats. It needs no credentials, browser, service or model.

```sh
uv run --frozen --offline python examples/autonomous/feature_cycle.py
```

With a cold cache both checks pass. Exploration asks whether a cached zero
survives a seat release. Two previews disagree. The audit sends just that
check back to design. A revised probe recreates the first preview after a
release twice. Both readings contradict the rule. The report says
`FAIL  2/2 mandatory checked`. The empty-seat check still uses its first reading.
Evidence IDs vary per run. Each ID identifies the digest of an actual journal
record. The example removes its temporary directory on exit.

## Use the decision API on its own

Import `qa_autonomous.feature.audit` from the matching AgentQit build. This
experimental Python API has no workspace, model, fixture or adapter imports.
The following example assumes that a trusted host already verified a local
requirement and evaluated one journal observation.

```python
from qa_autonomous.feature.audit import Audit, Evidence, Target
from qa_autonomous.sdk.design import Requirement, Source
from qa_autonomous.sdk.messages import digest

now = "2026-03-16T00:00:10Z"
source = Source(ref="rule", kind="requirement", revision="v3", excerpt="Keep reserved seats.")
criterion = Requirement(name="reserve", source="rule", behavior=source.excerpt,
                        risk="A seat could be offered twice.", priority="high")
target = Target(check="held", criterion="reserve", subject="seat-1",
                operation="seat.read", binding=digest(["catalog-3", "held", "rule-1"]))
audit = Audit(run="sample", revision="v8", build="b2", pins=(("rule", "v3"),),
              sources=(source,), criteria=(criterion,), targets=(target,))
step = audit.next(now)
assert (step.stage, step.targets) == ("execute", ("held",))

# Capture this scope before the host reads. Verify it against the journal on return.
scope = audit.scope("held")
fact = Evidence(check="held", scope=scope, refs=("journal-1",), observed_at=now,
                valid_until="2026-03-16T00:05:10Z", expected="held", actual="held",
                verdict="PASS", reason="Reservation still holds.")
audit = audit.record(fact)
assert audit.next(now).stage == "explore"
audit = audit.skip_exploration("The offline fixture exposes only one seat and one session.")
assert audit.next(now).stage == "audit"
assert audit.review(now).stage == "report"
print(audit.report(now).text())
```

The host owns the obligation list, pinned source references and revisions,
authorized subjects, operation definitions, independent oracle and clock.
Use a binding digest over the approved inputs, rule and operation definition.
Supply an opaque subject reference. Scope also binds the run, task key,
build, revision, change and context snapshots, criterion source and target.
Changing the task key or a change revision retires the earlier evidence.
Reordering sources preserves obligations. A digest correlates data.
The host must authenticate it and protect the private journal.

A designer may propose interpretations, risks, questions and scenarios.
Only verified requirements and approved contracts support a criterion.
Keep hypotheses in `questions` until resolved. A tool status alone supplies no
business observation. Only a trusted evaluator may create `Evidence`. Include
the projected actual and expected values, the original observation window
and unique record references. Use `INCONCLUSIVE` for conflicting readings.
Keep secrets and raw responses out of these projections.

## Follow decisions

Each call returns data. The host decides whether to perform the proposed work.
There is no automatic dispatch, authorization or retry.

| Stage | Host action |
| --- | --- |
| `sources` | Read the task and verify every pin. Missing, empty or changed sources stay open. |
| `criteria` | Confirm behaviors and resolve questions. Changes and context only inform risk. |
| `design` | Bind at least one mandatory check per criterion. Compare a replacement with `audit.revised(plan)`. |
| `execute` | Use only the selected check IDs. Record local blockers as `Gap(reason=..., ref=check_id)` so independent observations can continue. |
| `explore` | Investigate an adjacent risk with `audit.explore(question, fresh_fact, now)` or give a nonblank reason to skip. |
| `audit` | Call `audit.review(now)`. An unresolved obligation returns to design. A confirmed failure closes the question. |
| `report` | Render `audit.report(now)`. The report always audits again, even on early exit. |

After a change ask `next(now)` again. The same record is idempotent.
A dispute reopens only its binding. Extra matches cannot erase a confirmed
failure. A revised plan retains history and retires superseded evidence.
Stop when no binding or fact changes, when admission is lost or when the
host's budget expires. Call `audit.report(now, stop="BUDGET_EXHAUSTED")`
directly at any stage. It records unresolved work without a model call.
Keep the immutable `Report.model_dump_json()` alongside the original private
journal. `Report.model_validate_json(saved).text()` reproduces the view at
the original time. Re-auditing later can reveal expired evidence.
Pass the actual sequence of decisions as `steps=tuple(steps)` to retain
the path and reasons for returning to design. A host error should stop
the loop with a safe reason code and the last verified state.

## Connect existing hosts

- For [FeatureAgent](feature-design.md), use `from_feature` in
  `qa_autonomous.feature.audit_inputs` with the inspected task, run ID, build,
  independent source pins and preassigned subject IDs by case. Pass
  `observe=step.targets` to `agent.execute` for an observation-only subset.
  It rechecks the full design, sources and inventory, disables all fixture
  transitions and requires already prepared subjects. A partial result
  cannot establish a full pass. Pass `oracle=host.oracle` and
  `verify=host.verify` to `collect`. The oracle recomputes the expected value
  from the approved objective and vector independently of the outcome.
  A discrepancy leaves the check inconclusive with `ORACLE_MISMATCH`.
  The verifier checks scope, reading and journal content and returns the
  original UTC observation and expiry stamps, or `None` if unavailable. The example
  implements this adapter. The ordinary execution path retains its existing
  authorization, reservation and reconciliation rules.
- For a stored [autonomous run](autonomous.md), load the trusted `Run` through
  the existing repository. Call `from_run(run, sources=verified_sources)`
  from the same adapter module with the pinned plan source. It checks record
  identity, checksums, completeness and prerequisite references. Every mandatory
  precondition requires a fresh host-confirmed pass even if no check links to
  it. A failed precondition leaves a gap. The same fresh verdicts determine
  coverage and whether a dependent check can be selected. Every dependency
  in `Target.prerequisites` must have passed by the time of the dependent
  observation and still be valid at audit time. The stored host
  assessment supplies the domain decision. Continue execution through
  the existing runner, which owns ordering and permissions. This view never
  updates a stored run or replaces a published report.

A single criterion may cover multiple checks. For example, a switch can
require a lit lamp when on and a dark lamp when off. In a journal audit,
each `Target.expectation` retains its own planned result, including before
any observations. The source describes the shared criterion. A confirmed
mandatory failure takes precedence over missing checks. Otherwise every
mandatory check needs a current pass. A failed prerequisite blocks its
dependents, and a failed setup precondition is inconclusive.

A journal report can show a passing product verdict while `next(now)` still
suggests exploration. Record the investigation or a reason to skip it before
closing the QA cycle.

The example's 12 decisions are a local budget. The library imposes no
fixed stage count. A host should additionally enforce its own deadline,
read and model budgets and keep uncertain writes fenced across restarts.
