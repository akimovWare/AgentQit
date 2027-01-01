"""Offline, deterministic telescope reservation example. No network or credentials."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import Field, ValidationError, model_validator

from qa_autonomous.core.plan import Check, Grant, Plan
from qa_autonomous.core.state import Assessment, Observation, Run, Scope
from qa_autonomous.sdk.messages import (
    Action,
    Decision,
    Id,
    Message,
    Reply,
    Step,
    UniqueJSON,
    Usage,
    digest,
    rejected,
    utc_now,
)
from qa_autonomous.sdk.registry import Pin, inspect_provider

type Case = Literal["pass", "defect", "missing", "mixed", "wait"]


class LocalProfile(Message):
    api_version: Literal["qa.autonomous/v1"] = Field(alias="apiVersion")
    providers: dict[Literal["model"], Id]
    pin: Pin | None = None

    @model_validator(mode="after")
    def valid(self) -> Self:
        name = self.providers.get("model")
        if not name or (self.pin and (self.pin.provider != name or self.pin.role != "model")):
            raise ValueError("Invalid provider role")
        if not self.pin and name not in ("rehearsal", "alternate"):
            raise ValueError("Missing provider pin")
        return self

    def doctor(self) -> dict:
        meta = (
            inspect_provider(self.pin).manifest.model_dump()
            if self.pin
            else {"provider": self.providers["model"], "role": "model", "transport": "python", "version": "1.0.0"}
        )
        return {"model": meta, "profile_hash": digest(self), "live": False, "network_checked": False}

    def model(self):
        if self.pin:
            return inspect_provider(self.pin).create(None)
        return Rehearsal(self.providers["model"])


def load_profile(name: str, directory: Path | None = None) -> LocalProfile:
    if name in {"demo", "alternate"}:
        return LocalProfile(
            apiVersion="qa.autonomous/v1", providers={"model": "rehearsal" if name == "demo" else "alternate"}
        )
    import re

    if not directory or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", name):
        raise rejected("UNKNOWN_PROFILE")
    file = directory / f"{name}.json"
    try:
        if file.is_symlink() or file.stat().st_size > 32768:
            raise rejected("INVALID_PROFILE")
        return LocalProfile.model_validate_json(file.read_bytes())
    except (OSError, ValidationError):
        raise rejected("INVALID_PROFILE") from None


class Brief(UniqueJSON, Message):
    goal: Annotated[str, Field(min_length=1, max_length=512)]
    revision: Id
    site: Id


CEDAR = Brief(goal="Check which observation slots at Cedar Ridge may be reserved.", revision="almanac-4", site="cedar")
MEADOW = Brief(goal="Check open and maintenance slots at North Meadow.", revision="winter-1", site="meadow")


def require_demo(brief: Brief) -> None:
    if brief not in (CEDAR, MEADOW):
        raise rejected("UNSUPPORTED_GOAL", "No checks are bound to this brief. Use demo or the observatory example.")


def read_brief(task: str) -> Brief:
    if task == "demo":
        return CEDAR
    source = Path(task)
    try:
        if source.is_symlink() or source.stat().st_size > 4096:
            raise rejected("INVALID_BRIEF")
        return Brief.model_validate_json(source.read_bytes())
    except (OSError, ValidationError):
        raise rejected("INVALID_BRIEF") from None


def make_plan(brief: Brief, case: Case) -> Plan:
    require_demo(brief)
    checks = tuple(
        Check(
            check_id=slot,
            criterion="sky-" + slot,
            requirement="rule-" + slot,
            expectation=expectation,
            operation="dome.preview",
            subject=slot,
            rule=rule,
            risk=risk,
            technique="state-transition",
        )
        for slot, expectation, rule, risk in [
            ("clear", "An open slot may be reserved.", "allow", "Open slots may be blocked."),
            ("service", "A slot reserved for maintenance must be unavailable.", "deny", "Maintenance may be ignored."),
        ]
    )
    return Plan(
        mode="demo",
        goal=brief.goal,
        project="observatory",
        source=brief.site,
        revision=brief.revision,
        build="dome-" + case,
        catalog="dome-v1",
        policy="local-only",
        environment="local",
        checks=checks,
    )


class Rehearsal:
    def __init__(self, name: str = "rehearsal"):
        self.name = name
        self.closed = False

    async def decide(self, step: Step) -> Reply:
        if self.closed or step.provider != self.name:
            raise rejected("PROVIDER_CHANGED")
        action = Action(
            kind="propose_action",
            check_id=step.checks[0],
            operation=step.operations[0],
            input_refs=step.input_refs,
            expected_ref=step.facts[0].ref,
        )
        return Reply(
            schema="qa.reply/v1",
            **step.address(),
            decision=Decision(schema="qa.decision/v1", plan_version=step.plan_version, proposal=action),
            usage=Usage(input_tokens=0, output_tokens=0, meter_complete=True),
        )

    async def aclose(self) -> None:
        self.closed = True


class Observatory:
    def __init__(self, plan: Plan):
        self.plan = plan
        self.session = "session-" + uuid4().hex
        self.closed = False

    async def grant(self, run: Run) -> Grant:
        return Grant(
            actor="local",
            project="observatory",
            plan_ref=self.plan.ref,
            valid_until=run.deadline_at,
            generation=1,
            active=not self.closed,
            read_scope=(("dome.preview", "clear"), ("dome.preview", "service")),
        )

    async def ready(self, run: Run) -> bool:
        return self.plan.build != "dome-wait" or run.waits >= 2

    async def prepare(self, action: Action, scope: Scope) -> None:
        if (
            action.operation != "dome.preview"
            or action.input_refs != (scope.subject,)
            or self.plan.environment != "local"
        ):
            raise rejected("INVALID_PREVIEW")

    async def observe(self, action: Action, scope: Scope) -> Observation:
        await self.prepare(action, scope)
        from qa_autonomous.core.state import after

        case = self.plan.build.removeprefix("dome-")
        now = utc_now()
        return Observation(
            **scope.model_dump(),
            session_id=self.session,
            operation_run_id="read-" + uuid4().hex,
            evidence_attempt_id="ev-" + uuid4().hex,
            observed_at=now,
            valid_until=after(now, 600),
            complete=not (scope.subject == "service" and case in {"missing", "mixed"}),
            http_status=200,
            data={"available": (scope.subject == "clear") != (case in {"defect", "mixed"})},
        )

    def evaluate(self, check: Check, observation: Observation, run: Run) -> Assessment:
        expected = check.rule == "allow"
        actual = observation.data.get("available")
        if observation.http_status != 200 or type(actual) is not bool:
            return Assessment(
                verdict="INCONCLUSIVE", reason="Incomplete preview.", expected=str(expected), actual="missing"
            )
        return Assessment(
            verdict="PASS" if actual == expected else "FAIL",
            expected=str(expected),
            actual=str(actual),
            reason="Preview matches the rule." if actual == expected else "Preview contradicts the rule.",
        )

    async def aclose(self) -> None:
        self.closed = True
