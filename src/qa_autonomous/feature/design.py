"""Bounded design loop with independent coverage checks on immutable source snapshots."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from itertools import combinations, count, product
from math import prod

from pydantic import ValidationError

from qa_autonomous.sdk.design import (
    Analysis,
    Design,
    Designer,
    Feature,
    Feedback,
    Gap,
    Objective,
    Proposal,
    Requirement,
    Scenario,
    Value,
    Vector,
)
from qa_autonomous.sdk.messages import digest, rejected

MAX_CASES = 96


def _pairs(values: tuple[Value, ...]) -> set[tuple[Value, ...]]:
    return set(combinations(values, min(2, len(values))))


def vectors(objective: Objective) -> Iterator[Vector]:
    """Full decision table, or deterministic greedy pair coverage over approved levels."""
    axes = [tuple(Value(name=f.name, value=v) for v in f.levels) for f in objective.factors]
    size = prod(map(len, axes))
    if size > (MAX_CASES if objective.coverage == "all" else 4096):
        raise rejected("DESIGN_SPACE_LIMIT")
    candidates = product(*axes)
    if objective.coverage == "all":
        for row in candidates:
            yield Vector(objective=objective.name, values=row)
        return
    rows = {row: _pairs(row) for row in candidates}
    pending = set().union(*rows.values())
    for _ in range(MAX_CASES):
        best = max(rows, key=lambda row: len(rows[row] & pending))
        yield Vector(objective=objective.name, values=best)
        pending -= rows.pop(best)
        if not pending:
            return
    raise rejected("DESIGN_SPACE_LIMIT")


def _snapshot(feature: Feature) -> Feature:
    # model_copy(update=...) skips validation. Detach the designer's input from the host's bindings.
    try:
        return Feature.model_validate(feature.model_dump())
    except ValidationError:
        raise rejected("INVALID_FEATURE") from None


def _complete(feature: Feature, analysis: Analysis) -> list[Gap]:
    available = tuple(s for s in feature.sources if not s.unavailable)
    requirements = {s.ref for s in available if s.kind == "requirement"}
    sources = requirements | {s.ref for s in available if s.kind == "contract"}
    changes = {s.ref for s in available if s.kind == "change"}
    refs = {r.source for r in analysis.requirements}
    if (
        len({r.name for r in analysis.requirements}) != len(analysis.requirements)
        or not refs <= sources
        or not set(analysis.changes) <= changes
    ):
        raise rejected("UNGROUNDED_ANALYSIS")
    result = [Gap(reason="unexamined_change", ref=ref) for ref in sorted(changes - set(analysis.changes))]
    result.extend(Gap(reason="unexamined_requirement", ref=ref) for ref in sorted(requirements - refs))
    missing = {s.ref for s in feature.sources if s.unavailable}
    result.extend(Gap(reason="unavailable_source", ref=ref) for ref in sorted(missing))
    pinned = {ref for obj in feature.objectives for ref, _ in obj.source_pins}
    if (
        feature.incomplete
        or (missing and not pinned)
        or not changes
        or any(not s.excerpt.strip() for s in available if s.ref in refs | requirements | changes | pinned)
    ):
        result.append(Gap(reason="incomplete_sources", ref=feature.key))
    if analysis.questions:
        result.append(Gap(reason="open_question", ref=feature.key))
    return result


def required_pins(feature: Feature, objective: Objective) -> tuple[tuple[str, str], ...]:
    """In a mixed plan, an unassigned objective depends on the entire snapshot."""
    if objective.source_pins or not any(obj.source_pins for obj in feature.objectives):
        return objective.source_pins
    return tuple((s.ref, s.revision) for s in feature.sources)


def _independent(feature: Feature) -> set[str]:
    """Only the host can narrow an objective to a verified subset of a partial snapshot."""
    available = {(s.ref, s.revision) for s in feature.sources if not s.unavailable}
    return {
        obj.name
        for obj in feature.objectives
        if (obj.source_pins or len(available) == len(feature.sources)) and set(obj.source_pins) <= available
    }


def _valid_vector(vector: Vector, objective: Objective) -> bool:
    values = {v.name: v.value for v in vector.values}
    return len(objective.factors) == len(values) and all(values.get(f.name) in f.levels for f in objective.factors)


def review(feature: Feature, analysis: Analysis, proposal: Proposal) -> tuple[Gap, ...]:
    """Do not accept a coverage or feasibility assertion from the designer."""
    feature = _snapshot(feature)
    gaps = _complete(feature, analysis)
    objectives = {obj.name: obj for obj in feature.objectives}
    requirements = {r.name: r for r in analysis.requirements}
    names: set[str] = set()
    seen: set[str] = set()
    covered: set[str] = set()
    pairs: dict[str, set] = {name: set() for name in objectives}
    for case in proposal.cases:
        if case.name in names:
            gaps.append(Gap(reason="duplicate_case", ref=case.name))
        names.add(case.name)
        requirement = requirements.get(case.requirement)
        if requirement is None:
            gaps.append(Gap(reason="unknown_requirement", ref=case.name))
            continue
        vector = case.vector
        obj = vector and objectives.get(vector.objective)
        if vector is None or obj is None or obj.source != requirement.source:
            gaps.append(Gap(reason="unbound_oracle", ref=case.name))
            continue
        if not _valid_vector(vector, obj) or obj.capability not in case.capabilities:
            gaps.append(Gap(reason="invalid_binding", ref=case.name))
            continue
        if vector.key in seen:
            gaps.append(Gap(reason="duplicate_vector", ref=case.name))
            continue
        seen.add(vector.key)
        covered.add(case.requirement)
        ordering = {f.name: i for i, f in enumerate(obj.factors)}
        pairs[obj.name].update(_pairs(tuple(sorted(vector.values, key=lambda v: ordering[v.name]))))
    gaps.extend(Gap(reason="untested_requirement", ref=ref) for ref in sorted(requirements.keys() - covered))
    eligible = _independent(feature)
    for obj in feature.objectives:
        if obj.name not in eligible:
            continue
        for vector in vectors(obj):
            if obj.coverage == "all" and vector.key in seen:
                continue
            if obj.coverage == "pairwise" and _pairs(vector.values) <= pairs[obj.name]:
                continue
            gaps.append(Gap(reason="missing_vector", ref=obj.name, missing=vector))
            if len(gaps) > MAX_CASES * 3:
                raise rejected("DESIGN_SPACE_LIMIT")
    return tuple(gaps)


def observable_cases(
    design: Design, reviewed: tuple[Gap, ...], *, feature: Feature | None = None
) -> tuple[Scenario, ...]:
    """Keep local binding failures out of reads. Unknown or ambiguous scope blocks the proposal."""
    if design.gaps != reviewed or any(
        g.reason
        not in {"missing_vector", "untested_requirement", "open_question", "invalid_binding", "unavailable_source"}
        for g in reviewed
    ):
        return ()
    invalid = {g.ref for g in reviewed if g.reason == "invalid_binding"}
    cases = tuple(case for case in design.proposal.cases if case.name not in invalid)
    if not any(g.reason == "unavailable_source" for g in reviewed):
        return cases
    if not feature or feature.ref != design.feature_ref:
        return ()
    eligible = _independent(feature)
    return tuple(case for case in cases if case.vector and case.vector.objective in eligible)


def _classify(feature: Feature, proposal: Proposal) -> tuple:
    index = {p.vector.key: p for p in feature.previous}
    rows = []
    for case in proposal.cases:
        prior = case.vector and index.get(case.vector.key)
        state = "new" if not prior else ("keep" if prior.revision == feature.revision else "update")
        rows.append((case.name, state, prior.ref if prior else None))
    return tuple(rows)


async def design(feature: Feature, designer: Designer, *, attempts: int | None = None, timeout: int = 120) -> Design:
    if (attempts is not None and (type(attempts) is not int or attempts < 1)) or not 1 <= timeout <= 600:
        raise rejected("DESIGN_LIMIT")
    inputs = _snapshot(feature)
    if not any(s.kind in {"requirement", "contract"} and not s.unavailable for s in inputs.sources):
        raise rejected("INCOMPLETE_SOURCES")
    feedback = None
    history: list[str] = []
    try:
        async with asyncio.timeout(timeout):
            analysis = await designer.analyze(inputs)
            _complete(feature, analysis)
            previous_gaps = None
            for iteration in count(1):
                await asyncio.sleep(0)
                proposal = await designer.propose(inputs, analysis, feedback)
                gaps = review(feature, analysis, proposal)
                refinable = any(
                    g.reason
                    in {
                        "unknown_requirement",
                        "untested_requirement",
                        "duplicate_case",
                        "duplicate_vector",
                        "missing_vector",
                        "invalid_binding",
                    }
                    for g in gaps
                )
                # Cosmetic rewrites do not count as progress. A new attempt must close an obligation.
                current_gaps = frozenset(
                    (g.reason, g.missing.key if g.missing else g.ref if g.reason == "untested_requirement" else "")
                    for g in gaps
                )
                stalled = previous_gaps is not None and not current_gaps < previous_gaps
                if (
                    not refinable
                    or not feature.objectives
                    or digest(proposal) in history
                    or iteration == attempts
                    or stalled
                ):
                    return Design(
                        feature_ref=feature.ref,
                        analysis=analysis,
                        proposal=proposal,
                        gaps=gaps,
                        iterations=iteration,
                        previous_proposals=tuple(history),
                        reused=_classify(feature, proposal),
                    )
                previous_gaps = current_gaps
                history.append(digest(proposal))
                feedback = Feedback(previous=proposal, gaps=gaps)
    except TimeoutError:
        raise rejected("DESIGN_TIMEOUT") from None
    raise rejected("DESIGN_LIMIT")


class TableDesigner:
    """Offline reference designer for structured acceptance tables. Never infers an oracle from a diff."""

    async def analyze(self, feature: Feature) -> Analysis:
        changes = [s for s in feature.sources if s.kind == "change" and not s.unavailable]
        targets = {obj.source for obj in feature.objectives}
        return Analysis(
            summary=(" ".join(s.excerpt for s in changes) or "No change evidence supplied")[:500],
            changes=tuple(s.ref for s in changes),
            requirements=tuple(
                Requirement(
                    name=s.ref,
                    source=s.ref,
                    behavior=s.excerpt[:500],
                    risk=f"A change may violate {s.ref} at a decision boundary",
                    priority="high",
                )
                for s in feature.sources
                if not s.unavailable and (s.kind == "requirement" or s.ref in targets)
            ),
            questions=(),
        )

    async def propose(self, feature: Feature, analysis: Analysis, feedback: Feedback | None) -> Proposal:
        if not feature.objectives:
            raise rejected("OBJECTIVES_REQUIRED")
        cases = []
        rules = {r.source: r for r in analysis.requirements}
        for obj in feature.objectives:
            if obj.source not in rules:
                continue
            for vector in vectors(obj):
                if len(cases) == MAX_CASES:
                    raise rejected("DESIGN_SPACE_LIMIT")
                levels = {v.name: v.value for v in vector.values}
                on_edge = any(levels[f.name] == f.boundary for f in obj.factors)
                technique = "boundary" if on_edge else "decision"
                if len(obj.factors) == 1 and not on_edge:
                    technique = "partition"
                state = ", ".join(f"{f.name}={levels[f.name]}" for f in obj.factors if f.location == "state")
                inputs = ", ".join(f"{f.name}={levels[f.name]}" for f in obj.factors if f.location == "input")
                cases.append(
                    Scenario(
                        name=f"case-{vector.key[:16]}",
                        requirement=rules[obj.source].name,
                        title=f"Check {obj.name} with {state or 'baseline state'} and {inputs or 'no inputs'}"[:500],
                        technique="regression" if obj.regression else technique,
                        setup=state[:500] or "Use an isolated subject",
                        action=f"Observe {obj.capability} {inputs}"[:500].strip(),
                        expected=rules[obj.source].behavior,
                        capabilities=(obj.capability,),
                        vector=vector,
                    )
                )
        if not cases:
            raise rejected("INCOMPLETE_SOURCES")
        return Proposal(cases=tuple(cases))
