"""Translate trusted feature and journal data into the same pure audit inputs."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from qa_autonomous.core.state import Run
from qa_autonomous.feature.agent import Prepared
from qa_autonomous.feature.audit import Audit, Evidence, Target
from qa_autonomous.feature.design import observable_cases, required_pins, review
from qa_autonomous.feature.runner import Observation, Result, Signal
from qa_autonomous.sdk.design import Gap, Objective, Requirement, Source, Vector
from qa_autonomous.sdk.messages import Stamp, digest, rejected


def from_feature(
    task: Prepared, *, run: str, build: str, pins: Mapping[str, str], subjects: Mapping[str, str]
) -> Audit:
    """Bind the host's subject assignments before accepting any readings."""
    feature, design = task.feature, task.design
    if feature.ref != design.feature_ref:
        raise rejected("SOURCE_MOVED")
    task.require_approved()
    reviewed = review(feature, design.analysis, design.proposal)
    gaps = list(dict.fromkeys((*task.gaps, *reviewed)))
    sources = {s.ref: s for s in feature.sources}
    objectives = {obj.name: obj for obj in feature.objectives}
    required = {ref for obj in feature.objectives for ref, _ in required_pins(feature, obj)}
    required.update(c.source for c in design.analysis.requirements)
    gaps.extend(
        Gap(reason="unverified_source", ref=s.ref)
        for s in feature.sources
        if not s.unavailable and (s.kind in {"change", "requirement"} or s.ref in required) and s.ref not in pins
    )
    # Display the host's approved text. Model paraphrases and risks cannot replace it.
    criteria = tuple(
        c.model_copy(update={"behavior": sources[c.source].excerpt[:500]}) for c in design.analysis.requirements
    )
    cases = observable_cases(design, reviewed, feature=feature)
    capabilities = {cap for case in design.proposal.cases for cap in case.capabilities}
    unavailable = {g.ref for g in task.inventory.gaps}
    targets = []
    for case in cases:
        if (
            len(case.capabilities) != 1
            or unavailable - capabilities
            or case.capabilities[0] in unavailable
            or not any(b.capability == case.capabilities[0] for b in task.inventory.available)
        ):
            gaps.append(Gap(reason="missing_capability", ref=case.name))
            continue
        if case.name not in subjects or not case.vector:
            gaps.append(Gap(reason="unbound_target", ref=case.name))
            continue
        binding = task.inventory.resolve(case.capabilities[0])
        objective = objectives[case.vector.objective]
        # The same value can be a fixture requirement or an operation input.
        locations = {factor.name: factor.location for factor in objective.factors}
        targets.append(
            Target(
                check=case.name,
                criterion=case.requirement,
                subject=subjects[case.name],
                operation=binding.operation,
                binding=digest([case.vector.key, digest(binding), locations]),
                source_pins=objective.source_pins,
            )
        )
    return Audit(
        run=run,
        task=feature.key,
        revision=feature.revision,
        build=build,
        pins=tuple(pins.items()),
        sources=feature.sources,
        criteria=criteria,
        targets=tuple(targets),
        gaps=tuple(gaps),
        questions=design.analysis.questions,
    )


def collect(
    audit: Audit,
    task: Prepared,
    result: Result,
    *,
    oracle: Callable[[Objective, Vector], Signal],
    verify: Callable[[str, Observation], tuple[Stamp, Stamp] | None],
    now: Stamp,
    question: str | None = None,
) -> Audit:
    """Verify each full reading against the host journal and its original validity window."""
    if (result.run, result.build, result.design) != (audit.run, audit.build, task.design.ref):
        raise rejected("EVIDENCE_SCOPE_MISMATCH")
    subjects = {t.check: t.subject for t in audit.targets}
    current = from_feature(task, run=audit.run, build=audit.build, pins=dict(audit.pins), subjects=subjects)
    if (
        current.task != audit.task
        or current.revision != audit.revision
        or current.targets != audit.targets
        or set(current.sources) != set(audit.sources)
        or current.criteria != audit.criteria
        or not set(current.questions) <= set(audit.questions)
        or current.next(now).stage == "sources"
        or audit.next(now).stage == "sources"
        or not set(current.gaps) <= set(audit.gaps)
    ):
        raise rejected("EVIDENCE_SCOPE_MISMATCH")
    if len({row.case for row in result.outcomes}) != len(result.outcomes):
        raise rejected("DUPLICATE_EVIDENCE")
    objectives = {obj.name: obj for obj in task.feature.objectives}
    cases = {c.name: c for c in task.design.proposal.cases}
    gaps = list(audit.gaps)
    for row in result.outcomes:
        key = row.case
        if key not in subjects:
            raise rejected("UNBOUND_TARGET")
        if not row.readings or row.expected is None:
            gaps.append(Gap(reason=row.reason if row.verdict == "INCONCLUSIVE" else "NO_EVIDENCE", ref=key))
            continue
        case = cases[key]
        binding = task.inventory.resolve(case.capabilities[0])
        scope = audit.scope(key)
        windows = []
        for r in row.readings:
            if (
                r.subject != row.subject
                or r.subject != subjects[key]
                or r.build != result.build
                or r.operation != binding.operation
                or r.definition != binding.definition_sha256
                or r.vector != case.vector.key
            ):
                raise rejected("EVIDENCE_SCOPE_MISMATCH")
            window = verify(scope, r)
            if window:
                windows.append(window)
        if (
            len(windows) != len(row.readings)
            or len({r.attempt for r in row.readings}) != len(windows)
            or len({r.evidence for r in row.readings}) != len(windows)
        ):
            gaps.append(Gap(reason="UNVERIFIED_EVIDENCE", ref=key))
            continue
        observed, expiry = max(w[0] for w in windows), min(w[1] for w in windows)
        if observed > now or observed >= expiry:
            gaps.append(Gap(reason="INVALID_WINDOW", ref=key))
            continue
        values = {digest(r.value) for r in row.readings}
        expected = oracle(objectives[case.vector.objective], case.vector)
        matches = digest(expected) in values
        verdict, reason = "INCONCLUSIVE", row.reason
        if digest(expected) != digest(row.expected):
            reason = "ORACLE_MISMATCH"
        elif row.verdict == "PASS" and matches and len(values) == 1:
            verdict = "PASS"
        elif row.verdict == "FAIL" and not matches and len(values) == 1 and len(windows) == 2:
            verdict = "FAIL"
        fact = Evidence(
            check=key,
            scope=scope,
            refs=tuple(r.evidence for r in row.readings),
            observed_at=observed,
            valid_until=expiry,
            verdict=verdict,
            reason=reason,
            expected=str(expected),
            actual=", ".join(str(r.value) for r in row.readings),
        )
        audit = audit.record(fact) if question is None else audit.explore(question, fact, now)
    return audit.model_copy(update={"gaps": tuple(dict.fromkeys(gaps))})


def _has_value(data: object) -> bool:
    if isinstance(data, dict):
        return any(_has_value(v) for v in data.values())
    if isinstance(data, list):
        return any(_has_value(v) for v in data)
    return data is not None and (not isinstance(data, str) or bool(data.strip()))


def from_run(run: Run, *, sources: tuple[Source, ...]) -> Audit:
    """Audit the existing repository's records, without trusting a published verdict or calling a model."""
    plan = run.plan
    criteria: dict[str, Requirement] = {}
    targets = []
    behavior = next((s.excerpt for s in sources if s.ref == plan.source and s.revision == plan.revision), plan.goal)
    for c in plan.checks:
        if c.criterion not in criteria:
            criteria[c.criterion] = Requirement(
                name=c.criterion, source=plan.source, behavior=behavior[:500], risk=c.risk, priority="normal"
            )
        targets.append(
            Target(
                check=c.check_id,
                criterion=c.criterion,
                expectation=c.expectation,
                mandatory=c.mandatory,
                subject=c.subject,
                operation=c.operation,
                binding=digest([plan.ref, c.requirement, c.rule]),
                prerequisites=c.prerequisites,
            )
        )
    audit = Audit(
        run=run.run_id,
        plan_ref=plan.ref,
        revision=plan.revision,
        build=plan.build,
        pins=((plan.source, plan.revision),),
        sources=sources,
        criteria=tuple(criteria.values()),
        targets=tuple(targets),
    )
    required = audit.required_checks
    gaps = [Gap(reason=reason, ref=key) for key, reason in run.gaps.items() if key in required]
    if run.reason:
        gaps.append(Gap(reason=run.reason, ref=run.run_id))
    if audit.next(run.created_at).stage in {"sources", "criteria"}:
        return audit.model_copy(update={"gaps": tuple(gaps)})
    valid = set()
    for c in plan.checks:
        r = run.records.get(c.check_id)
        if not r:
            continue
        o = r.observation
        if digest(o) != r.checksum or (
            o.run_id,
            o.plan_ref,
            o.check_id,
            o.operation,
            o.subject,
            o.build,
            o.catalog,
        ) != (run.run_id, plan.ref, c.check_id, c.operation, c.subject, plan.build, plan.catalog):
            raise rejected("CORRUPT_EVIDENCE")
        if o.complete and _has_value(o.data) and run.created_at <= o.started_at <= o.observed_at < o.valid_until:
            valid.add(c.check_id)
        elif c.check_id in required:
            gaps.append(Gap(reason="INCOMPLETE_EVIDENCE", ref=c.check_id))
    for c in plan.checks:
        if c.check_id not in valid:
            continue
        record = run.records[c.check_id]
        if any(k not in valid or run.records[k].assessment.verdict != "PASS" for k in c.prerequisites):
            if c.check_id in required:
                gaps.append(Gap(reason="UNMET_DEPENDENCY", ref=c.check_id))
            continue
        deps = [run.records[k] for k in c.prerequisites]
        if tuple(dep.ref for dep in deps) != record.refs:
            raise rejected("CORRUPT_EVIDENCE")
        obs, assessment = record.observation, record.assessment
        expires = min(r.observation.valid_until for r in [record, *deps])
        if obs.observed_at >= expires or any(dep.observation.observed_at > obs.observed_at for dep in deps):
            if c.check_id in required:
                gaps.append(Gap(reason="STALE_PRECONDITION", ref=c.check_id))
            continue
        audit = audit.record(
            Evidence(
                check=c.check_id,
                scope=audit.scope(c.check_id),
                refs=(record.ref,),
                observed_at=obs.observed_at,
                valid_until=expires,
                verdict="INCONCLUSIVE" if c.precondition and assessment.verdict != "PASS" else assessment.verdict,
                reason=assessment.reason,
                expected=assessment.expected,
                actual=assessment.actual,
            )
        )
    return audit.model_copy(update={"gaps": tuple(gaps)})
