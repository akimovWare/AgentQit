"""Data contracts for feature design. A designer never receives an execution handle."""

from __future__ import annotations

from typing import Annotated, Literal, Protocol, Self

from pydantic import AfterValidator, Field, model_validator

from qa_autonomous.sdk.messages import Id, Message, Operation, Refs, Text, UniqueJSON, digest

type Excerpt = Annotated[str, Field(min_length=1, max_length=4000)]
type Priority = Literal["critical", "high", "normal"]
type Technique = Literal["boundary", "partition", "decision", "transition", "regression", "negative", "exploration"]
type Level = Annotated[int, Field(ge=-(10**12), le=10**12)]
type Fingerprint = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


def _distinct_pins(pins: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    if len(dict(pins)) != len(pins):
        raise ValueError("Duplicate source reference")
    return pins


type SourcePins = Annotated[tuple[tuple[Id, Id], ...], Field(max_length=50), AfterValidator(_distinct_pins)]


class Source(UniqueJSON, Message):
    ref: Id
    kind: Literal["requirement", "contract", "change", "context", "existing"]
    revision: Id
    excerpt: Excerpt | Literal[""]
    unavailable: Id | None = Field(default=None, exclude_if=lambda reason: reason is None)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.unavailable is not None) != (self.excerpt == ""):
            raise ValueError("An unavailable source requires a reason and an empty excerpt")
        return self


class Factor(Message):
    """Integer levels in a product-defined unit. No floating point money or expressions."""

    name: Id
    location: Literal["state", "input"]
    levels: Annotated[tuple[Level, ...], Field(min_length=1, max_length=9)]
    boundary: Level | None = None

    @model_validator(mode="after")
    def valid(self) -> Self:
        if tuple(sorted(set(self.levels))) != self.levels:
            raise ValueError("Provide unique, increasing levels")
        if self.boundary is not None and not {self.boundary + i for i in (-1, 0, 1)} <= set(self.levels):
            raise ValueError("Include the value below, on and above the boundary")
        return self


class Objective(UniqueJSON, Message):
    """A trusted mapping from an acceptance source to a product oracle and a bounded test space."""

    name: Id
    source: Id
    capability: Id
    factors: Annotated[tuple[Factor, ...], Field(max_length=5)]
    coverage: Literal["all", "pairwise"] = "all"
    regression: bool = False
    source_pins: SourcePins = Field(default=(), exclude_if=lambda pins: not pins)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len(set(f.name for f in self.factors)) != len(self.factors):
            raise ValueError("Duplicate factor")
        if self.source_pins and self.source not in dict(self.source_pins):
            raise ValueError("Pin the acceptance source")
        return self


class Value(Message):
    name: Id
    value: Level


type Values = Annotated[tuple[Value, ...], Field(max_length=12)]


class Vector(Message):
    objective: Id
    values: Values

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len(set(v.name for v in self.values)) != len(self.values):
            raise ValueError("Duplicate value")
        return self

    @property
    def key(self) -> str:
        return digest([self.objective, {v.name: v.value for v in self.values}])


class Prior(Message):
    ref: Id
    vector: Vector
    revision: Id


class Feature(UniqueJSON, Message):
    schema_id: Literal["qa.feature/v1"] = Field(alias="schema")
    key: Id
    title: Text
    revision: Id
    sources: Annotated[tuple[Source, ...], Field(min_length=1, max_length=50)]
    objectives: Annotated[tuple[Objective, ...], Field(max_length=20)] = ()
    previous: Annotated[tuple[Prior, ...], Field(max_length=100)] = ()
    incomplete: bool = False

    @model_validator(mode="after")
    def valid(self) -> Self:
        refs = {s.ref: s.kind for s in self.sources}
        if len(refs) != len(self.sources) or "requirement" not in refs.values():
            raise ValueError("Provide unique sources and at least one requirement")
        if len({o.name for o in self.objectives}) != len(self.objectives):
            raise ValueError("Duplicate objective")
        if any(refs.get(o.source) not in ("requirement", "contract") for o in self.objectives):
            raise ValueError("A change cannot define expected behavior")
        revisions = {(s.ref, s.revision) for s in self.sources}
        for obj in self.objectives:
            if obj.source_pins and (
                not set(obj.source_pins) <= revisions or not any(refs[key] == "change" for key, _ in obj.source_pins)
            ):
                raise ValueError("Pin known source revisions including the change")
        if len({p.vector.key for p in self.previous}) != len(self.previous) or any(
            refs.get(p.ref) != "existing" for p in self.previous
        ):
            raise ValueError("Ambiguous existing case")
        return self

    @property
    def ref(self) -> str:
        return digest(self)


class Requirement(Message):
    name: Id
    source: Id
    behavior: Text
    risk: Text
    priority: Priority


class Analysis(Message):
    summary: Text
    changes: Annotated[tuple[Id, ...], Field(max_length=50)]
    requirements: Annotated[tuple[Requirement, ...], Field(min_length=1, max_length=32)]
    questions: Annotated[tuple[Text, ...], Field(max_length=10)]


class Scenario(Message):
    name: Id
    requirement: Id
    title: Text
    technique: Technique
    setup: Text
    action: Text
    expected: Text
    capabilities: Refs
    vector: Vector | None


class Proposal(Message):
    cases: Annotated[tuple[Scenario, ...], Field(min_length=1, max_length=96)]


class Gap(Message):
    reason: Id
    ref: Id
    missing: Vector | None = None


class Feedback(Message):
    previous: Proposal
    gaps: tuple[Gap, ...]


class Designer(Protocol):
    """Supply structured analysis, then refine a complete proposal against machine feedback."""

    async def analyze(self, feature: Feature) -> Analysis: ...
    async def propose(self, feature: Feature, analysis: Analysis, feedback: Feedback | None) -> Proposal: ...


class Binding(Message):
    capability: Id
    operation: Operation
    definition_sha256: Fingerprint


class Design(Message):
    feature_ref: Fingerprint
    analysis: Analysis
    proposal: Proposal
    gaps: tuple[Gap, ...]
    iterations: Annotated[int, Field(ge=1)]
    previous_proposals: tuple[Fingerprint, ...]
    reused: tuple[tuple[Id, Literal["keep", "update", "new"], Id | None], ...]

    @property
    def ref(self) -> str:
        return digest(self)
