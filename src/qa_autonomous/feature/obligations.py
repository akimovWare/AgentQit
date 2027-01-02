"""Separate model proposals from the project's independent acceptance criteria."""

from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import Field, ValidationError, model_validator

from qa_autonomous.core.discovery import SearchPolicy
from qa_autonomous.feature.advice import Limits
from qa_autonomous.feature.cycle_state import Profile, Request
from qa_autonomous.feature.results import Predictions, ResultContract
from qa_autonomous.sdk.completion import Recording
from qa_autonomous.sdk.design import Feature, Fingerprint, Gap
from qa_autonomous.sdk.messages import Id, Message, Operation, Text, UniqueJSON, canonical, digest, rejected
from qa_runtime.registry import OperationRegistry


class ProjectPolicy(UniqueJSON, Message):
    """Explicit, per-project settings. Existing supervised cycles retain their own defaults."""

    schema_id: Literal["qa.planning/v1"] = Field(alias="schema")
    project: Id
    search: SearchPolicy
    model: Limits
    max_reads: Annotated[int, Field(ge=1, le=200)]
    max_reviews: Annotated[int, Field(ge=1, le=20)]
    seconds: Annotated[int, Field(ge=1, le=86400)]
    require_regression: bool
    results: tuple[ResultContract, ...]

    @model_validator(mode="after")
    def explicit(self) -> Self:
        if self.model.model_fields_set != set(Limits.model_fields):
            raise ValueError("Specify every model budget in the project policy")
        if self.named:
            names = {r.signal for r in self.results}
            if None in names or len(names) != len(self.results):
                raise ValueError("Name every signal uniquely, or use one unnamed contract per operation")
        elif len({r.operation for r in self.results}) != len(self.results):
            raise ValueError("An operation can have only one unnamed result contract")
        return self

    @property
    def named(self) -> bool:
        return any(r.signal is not None for r in self.results)

    @property
    def contracts(self) -> dict[str, ResultContract]:
        """Legacy operation lookup. Named policies require an explicit signal."""
        if self.named:
            raise rejected("SIGNAL_REQUIRED")
        return {item.operation: item for item in self.results}

    def contract(self, operation: str | None, signal: str | None) -> ResultContract | None:
        return next((r for r in self.results if (r.operation, r.signal) == (operation, signal)), None)

    @classmethod
    def load(cls, path: Path) -> Self:
        try:
            return cls.model_validate_json(path.read_bytes())
        except (OSError, ValidationError):
            raise rejected("INVALID_PLANNING_POLICY") from None

    def request(self, goal: str, request_id: str, planning_ref: str) -> Request:
        return Request(
            schema="qa.cycle/v1",
            project=self.project,
            goal=goal,
            request_id=request_id,
            planning_ref=planning_ref,
            max_reads=self.max_reads,
            max_reviews=self.max_reviews,
            seconds=self.seconds,
        )


type Term = Annotated[str, Field(min_length=1, max_length=256)]


class Obligation(Message):
    source: Id
    behavior: Text
    category: Literal["mandatory", "regression", "exploratory"]
    queries: tuple[Term, ...]

    @property
    def projection(self) -> str | None:
        return None

    def required(self, policy: ProjectPolicy, feature: Feature | None = None) -> bool:
        return self.category == "mandatory" or (self.category == "regression" and policy.require_regression)


class Draft(UniqueJSON, Message):
    changes: tuple[Id, ...]
    facts: Annotated[tuple[Obligation, ...], Field(min_length=1)]

    def validate_sources(self, feature: Feature) -> None:
        rules = {s.ref for s in feature.sources if s.kind in {"requirement", "contract"} and not s.unavailable}
        changes = {s.ref for s in feature.sources if s.kind == "change" and not s.unavailable}
        if not set(self.changes) <= changes or any(f.source not in rules or not f.behavior.strip() for f in self.facts):
            raise rejected("UNGROUNDED_ANALYSIS")


class NamedFact(Obligation):
    signal: Id | None

    @property
    def projection(self) -> str | None:
        return self.signal

    def required(self, policy: ProjectPolicy, feature: Feature | None = None) -> bool:
        if feature is None:
            raise rejected("MISSING_FEATURE")
        if self.category == "regression":
            return policy.require_regression
        return self.category == "mandatory" and any(
            (obj.source, obj.capability) == (self.source, self.signal) for obj in feature.objectives
        )


class NamedDraft(Draft):
    facts: Annotated[tuple[NamedFact, ...], Field(min_length=1)]


class Selection(Message):
    fact: int = Field(ge=0)
    candidates: tuple[Operation, ...]
    operation: Operation | None
    refinement: Term | None

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        if self.operation is not None and (self.operation not in self.candidates or self.refinement is not None):
            raise ValueError("Choose one offered ID or request another search")
        return self


class Plan(UniqueJSON, Message):
    policy: ProjectPolicy
    feature_ref: Fingerprint
    draft: NamedDraft | Draft
    mode: Literal["full", "search"]
    full_catalog_tokens: int | None
    predictions: Predictions
    selections: tuple[Selection, ...]

    def selected(self) -> dict[int, str]:
        selected = {}
        for item in self.selections:
            if item.fact >= len(self.draft.facts) or item.fact in selected:
                raise rejected("INVALID_SELECTION")
            if item.operation is not None:
                selected[item.fact] = item.operation
        return selected


class ProposalRecord(UniqueJSON, Message):
    plan: Plan
    recording: Recording


class Coverage(Message):
    """A planning gap is never evidence for a product failure."""

    covered: tuple[Id, ...]
    gaps: tuple[Gap, ...]
    advisory: tuple[NamedFact | Obligation, ...]


def assess(plan: Plan, profile: Profile, registry: OperationRegistry) -> Coverage:
    """Cross-check against host pins *after* discovery. Never feed these answers to the planner."""
    feature = profile.feature
    if plan.feature_ref != feature.ref or profile.project != plan.policy.project:
        raise rejected("SOURCE_MOVED")
    plan.draft.validate_sources(feature)
    if feature.incomplete or any(s.unavailable or not s.excerpt.strip() for s in feature.sources):
        raise rejected("INCOMPLETE_SOURCES")
    # Each prepared observation must be unambiguous without inspecting the predicted value.
    if plan.policy.named != isinstance(plan.draft, NamedDraft):
        raise rejected("INVALID_DRAFT")
    approved = {}
    for goal in feature.objectives:
        check = profile.check(goal.capability)
        key = (goal.source, check.binding.operation, goal.capability if plan.policy.named else None)
        if goal.factors or key in approved:
            raise rejected("UNSUPPORTED_OBLIGATION")
        approved[key] = (goal, check)
    selected = plan.selected()
    contracts = {i: plan.policy.contract(op, plan.draft.facts[i].projection) for i, op in selected.items()}
    values = plan.predictions.values
    if set(values) != {f"F{i}" for i, contract in contracts.items() if contract is not None}:
        raise rejected("INVALID_PREDICTIONS")
    gaps = []
    advisory = []
    covered = []
    for i, fact in enumerate(plan.draft.facts):
        if not fact.required(plan.policy, feature):
            advisory.append(fact)
            continue
        op = selected.get(i)
        ref = f"fact-{i}"
        if op is None:
            gaps.append(Gap(ref=ref, reason="NO_SELECTION"))
            continue
        if (fact.source, op, fact.projection) not in approved:
            gaps.append(Gap(ref=ref, reason="UNAPPROVED_OBSERVATION"))
            continue
        goal, check = approved[fact.source, op, fact.projection]
        if (
            op not in registry.ids()
            or registry.get(op).mutating
            or digest(registry.describe(op)) != check.binding.definition_sha256
        ):
            gaps.append(Gap(ref=ref, reason="STALE_BINDING"))
        elif contracts[i] is None:
            gaps.append(Gap(ref=ref, reason="MISSING_RESULT_CONTRACT"))
        elif values[f"F{i}"] is None:
            gaps.append(Gap(ref=ref, reason="UNKNOWN_EXPECTATION"))
        elif not contracts[i].accepts(values[f"F{i}"]):
            gaps.append(Gap(ref=ref, reason="RESULT_TYPE_CONFLICT"))
        elif canonical(values[f"F{i}"]) != canonical(check.expected):
            gaps.append(Gap(ref=ref, reason="EXPECTATION_CONFLICT"))
        elif goal.name in covered:
            gaps.append(Gap(ref=ref, reason="DUPLICATE_COVERAGE"))
        else:
            covered.append(goal.name)

    # The project floor survives a model omission, reclassification or extra proposal.
    for obj in feature.objectives:
        if obj.name not in covered:
            gaps.append(Gap(ref=obj.name, reason="MISSING_OBLIGATION"))
    covered_refs = {obj.source for obj in feature.objectives if obj.name in covered}
    for source in feature.sources:
        if source.kind == "requirement" and source.ref not in covered_refs:
            gaps.append(Gap(ref=source.ref, reason="UNCOVERED_REQUIREMENT"))
        if source.kind == "change" and source.ref not in plan.draft.changes:
            gaps.append(Gap(ref=source.ref, reason="UNEXAMINED_CHANGE"))
    return Coverage(covered=tuple(covered), gaps=tuple(gaps), advisory=tuple(advisory))
