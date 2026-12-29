"""Strict wire messages shared by in-process and isolated providers."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure


def rejected(code: str, message: str = "The selected profile cannot authorize this step.") -> RuntimeFailure:
    return RuntimeFailure(ExitCode.BLOCKED, code, message, source="autonomous")


def canonical(value: object) -> bytes:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json", by_alias=True)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _timestamp(value: str) -> str:
    datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    return value


def _unique[T](values: tuple[T, ...]) -> tuple[T, ...]:
    if len(set(values)) != len(values):
        raise ValueError("Duplicate reference")
    return values


type Id = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")]
type Operation = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_./-]{0,119}$")]
type Stamp = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"), AfterValidator(_timestamp)]
type Count = Annotated[int, Field(ge=0)]
type Positive = Annotated[int, Field(ge=1)]
type Refs = Annotated[tuple[Id, ...], Field(min_length=1, max_length=40), AfterValidator(_unique)]
type Text = Annotated[str, Field(min_length=1, max_length=500)]
type Verdict = Literal["PASS", "FAIL", "INCONCLUSIVE"]
type Role = Literal["model", "tools", "source", "build", "store", "policy", "artifacts", "evaluator"]


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, serialize_by_alias=True)


class UniqueJSON:
    """Reject duplicate keys in raw plans and their envelopes before validation."""

    @classmethod
    def model_validate_json(cls, json_data: str | bytes | bytearray, **kwargs) -> Self:
        def unique(pairs):
            if len(dict(pairs)) != len(pairs):
                raise ValueError("Duplicate JSON key")

        try:
            json.loads(json_data, object_pairs_hook=unique)
        except (ValueError, RecursionError) as error:
            raise ValidationError.from_exception_data(
                cls.__name__, [{"type": "json_invalid", "loc": (), "ctx": {"error": str(error)}}]
            ) from None
        # Preserve strict JSON semantics, including arrays for tuple fields.
        return super().model_validate_json(json_data, **kwargs)


class Manifest(Message):
    schema_id: Literal["qa.provider/v1"] = Field(alias="schema")
    provider: Id
    version: Annotated[str, Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")]
    role: Role
    transport: Literal["python", "bridge"]
    capabilities: Refs

    @model_validator(mode="after")
    def consistent(self) -> Self:
        allowed = {
            "model": {"decide"},
            "tools": {"describe", "plan", "observe"},
            "source": {"snapshot"},
            "build": {"verify"},
            "policy": {"restrict"},
            "store": {"commit"},
            "artifacts": {"put", "read"},
            "evaluator": {"evaluate"},
        }
        if set(self.capabilities) != allowed[self.role]:
            raise ValueError("Incompatible provider capabilities")
        return self


class Fact(Message):
    ref: Id
    kind: Literal["requirement", "observation", "fixture", "build", "gap"]
    summary: Annotated[str, Field(min_length=1, max_length=300)]


class Address(Message):
    provider: Id
    run_id: Id
    attempt_id: Id
    call_id: Id
    plan_ref: Id
    plan_version: Positive
    deadline_at: Stamp


class Step(Address):
    schema_id: Literal["qa.step/v1"] = Field(alias="schema")
    goal: Annotated[str, Field(min_length=1, max_length=512)]
    checks: Annotated[tuple[Id, ...], Field(min_length=1, max_length=32), AfterValidator(_unique)]
    facts: Annotated[tuple[Fact, ...], Field(max_length=64)]
    operations: Annotated[tuple[Operation, ...], Field(max_length=50), AfterValidator(_unique)]
    input_refs: Annotated[tuple[Id, ...], Field(max_length=50), AfterValidator(_unique)]
    token_ceiling: Positive | None = None

    @model_validator(mode="after")
    def distinct_facts(self) -> Self:
        _unique(tuple(fact.ref for fact in self.facts))
        return self

    def address(self) -> dict:
        return self.model_dump(include=set(Address.model_fields))


class Criterion(Message):
    criterion_id: Id
    source_refs: Annotated[Refs, Field(max_length=32)]
    expectation: Text
    mandatory: bool
    rule_ref: Id


class PlanCheck(UniqueJSON, Message):
    check_id: Id
    criterion_ids: Annotated[Refs, Field(max_length=32)]
    risk: Text
    technique: Id
    precondition_refs: Annotated[tuple[Id, ...], Field(max_length=20), AfterValidator(_unique)]
    action_refs: Annotated[Refs, Field(max_length=30)]
    prerequisites: Annotated[tuple[Id, ...], Field(max_length=40), AfterValidator(_unique)]
    expected_refs: Annotated[Refs, Field(max_length=30)]
    within_seconds: Positive


def validate_prerequisites(nodes: dict[str, tuple[str, ...]]) -> None:
    """Check the graph without reordering the submitted checks or their references."""
    for deps in nodes.values():
        if len(set(deps)) != len(deps) or not set(deps) <= nodes.keys():
            raise ValueError("Invalid dependency")
    try:
        TopologicalSorter(nodes).prepare()
    except CycleError as error:
        raise ValueError("Cyclic plan") from error


class SubmitPlan(UniqueJSON, Message):
    kind: Literal["submit_plan"]
    criteria: Annotated[tuple[Criterion, ...], Field(min_length=1, max_length=32)]
    checks: Annotated[tuple[PlanCheck, ...], Field(min_length=1, max_length=32)]

    @model_validator(mode="after")
    def valid_graph(self) -> Self:
        nodes = {c.check_id: c.prerequisites for c in self.checks}
        if len(nodes) != len(self.checks):
            raise ValueError("A plan requires unique checks")
        validate_prerequisites(nodes)
        return self


class Action(Message):
    kind: Literal["propose_action"]
    check_id: Id
    operation: Operation
    input_refs: Refs
    expected_ref: Id


class Finding(Message):
    kind: Literal["record_finding"]
    check_id: Id
    symptom: Text
    refs: Refs


class Claim(Message):
    kind: Literal["submit_claim"]
    check_id: Id
    criterion_id: Id
    verdict: Verdict
    refs: Refs
    reason: Text


class Stop(Message):
    kind: Literal["stop"]
    reason: Literal["insufficient_evidence", "no_progress", "need_resolution", "done"]
    detail: Text


class Decision(UniqueJSON, Message):
    schema_id: Literal["qa.decision/v1"] = Field(alias="schema")
    plan_version: Positive
    proposal: Annotated[SubmitPlan | Action | Finding | Claim | Stop, Field(discriminator="kind")]


class Usage(Message):
    input_tokens: Count | None
    output_tokens: Count | None
    meter_complete: bool

    @model_validator(mode="after")
    def complete_counts(self) -> Self:
        if self.meter_complete and None in (self.input_tokens, self.output_tokens):
            raise ValueError("Missing usage")
        return self

    @property
    def total(self) -> int | None:
        if self.meter_complete:
            return self.input_tokens + self.output_tokens
        return None


class Reply(UniqueJSON, Address):
    schema_id: Literal["qa.reply/v1"] = Field(alias="schema")
    decision: Decision
    usage: Usage

    def verify(self, step: Step, now: str) -> None:
        if self.model_dump(include=set(Address.model_fields)) != step.address():
            raise rejected("REPLY_MISMATCH")
        if self.decision.plan_version != step.plan_version or now >= step.deadline_at:
            raise rejected("STALE_DECISION")
        if step.token_ceiling is not None and (
            (self.usage.input_tokens or 0) + (self.usage.output_tokens or 0) > step.token_ceiling
        ):
            raise rejected("MODEL_OVER_BUDGET")
        p = self.decision.proposal
        if isinstance(p, (Action, Finding, Claim)) and p.check_id not in step.checks:
            raise rejected("CHECK_OUT_OF_SCOPE")
        if isinstance(p, Action) and (
            p.operation not in step.operations
            or not set(p.input_refs) <= set(step.input_refs)
            or p.expected_ref not in {f.ref for f in step.facts if f.kind == "requirement"}
        ):
            raise rejected("ACTION_OUT_OF_SCOPE")
        if isinstance(p, (Finding, Claim)) and not set(p.refs) <= {
            f.ref for f in step.facts if f.kind == "observation"
        }:
            raise rejected("UNKNOWN_EVIDENCE")
