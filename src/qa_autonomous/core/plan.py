"""Validated obligations. The host chooses facts, criteria and exact bindings."""

from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from qa_autonomous.sdk.messages import Id, Message, Operation, Positive, Stamp, Text, digest, rejected


class Check(Message):
    check_id: Id
    criterion: Id
    requirement: Id
    expectation: Text
    operation: Operation
    subject: Id
    rule: Id
    risk: Text
    technique: Id
    prerequisites: tuple[Id, ...] = ()
    mandatory: bool = True
    precondition: bool = False


class Plan(Message):
    goal: Annotated[str, Field(min_length=1, max_length=512)]
    project: Id
    source: Id
    revision: Id
    build: Id
    catalog: Id
    policy: Id
    environment: Literal["local", "qa"]
    checks: Annotated[tuple[Check, ...], Field(min_length=1)]
    # Explicit ceilings remain readable for existing approved plans. New runs meter usage only.
    max_calls: Positive | None = None
    max_reads: Positive | None = None
    max_tokens: Positive | None = None
    version: Positive = 1

    @property
    def ref(self) -> str:
        return "plan-" + digest(self)

    @model_validator(mode="after")
    def valid_graph(self) -> Self:
        nodes = {c.check_id: c.prerequisites for c in self.checks}
        if len(nodes) != len(self.checks) or not any(c.mandatory and not c.precondition for c in self.checks):
            raise ValueError("A plan requires unique checks and a mandatory assertion")
        if any(limit is not None and len(nodes) > limit for limit in (self.max_calls, self.max_reads)):
            raise ValueError("Insufficient budget for the plan")
        for deps in nodes.values():
            if len(set(deps)) != len(deps) or not set(deps) <= nodes.keys():
                raise ValueError("Invalid dependency")
        try:
            TopologicalSorter(nodes).prepare()
        except CycleError as error:
            raise ValueError("Cyclic plan") from error
        return self


class Grant(Message):
    actor: Id
    project: Id
    plan_ref: Id
    valid_until: Stamp
    generation: Positive
    active: bool
    read_scope: tuple[tuple[Operation, Id], ...]

    def require(self, actor: str, plan: Plan, check: Check, now: str, generation: int) -> None:
        if (
            not self.active
            or now >= self.valid_until
            or self.generation != generation
            or self.actor != actor
            or self.project != plan.project
            or self.plan_ref != plan.ref
            or (check.operation, check.subject) not in self.read_scope
            or check not in plan.checks
        ):
            raise rejected("ACCESS_DENIED")
