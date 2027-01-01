"""Durable run state and deterministic evidence validation."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from qa_autonomous.core.plan import Check, Plan
from qa_autonomous.sdk.messages import Id, Message, Operation, Stamp, Text, UniqueJSON, Verdict, digest, rejected

type Status = Literal["QUEUED", "RUNNING", "WAITING", "FINALIZING", "COMPLETED", "BLOCKED", "ERROR", "CANCELLED"]
TERMINAL = frozenset({"COMPLETED", "BLOCKED", "ERROR", "CANCELLED"})


def after(now: str, seconds: int) -> str:
    return (datetime.fromisoformat(now) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Scope(Message):
    run_id: Id
    attempt_id: Id
    call_id: Id
    plan_ref: Id
    check_id: Id
    subject: Id
    operation: Operation
    build: Id
    catalog: Id
    started_at: Stamp


class Observation(Scope):
    session_id: Id
    operation_run_id: Id
    evidence_attempt_id: Id
    observed_at: Stamp
    valid_until: Stamp
    complete: bool
    http_status: Annotated[int, Field(ge=100, le=599)] | None
    data: dict[str, JsonValue]

    def validate_for(self, scope: Scope, now: str) -> None:
        if self.model_dump(include=set(Scope.model_fields)) != scope.model_dump():
            raise rejected("EVIDENCE_SCOPE_MISMATCH")
        if not self.complete or not self.started_at <= self.observed_at <= now < self.valid_until:
            raise rejected("INCOMPLETE_EVIDENCE")


class Assessment(Message):
    verdict: Verdict
    reason: Text
    expected: Text
    actual: Text


class Record(Message):
    observation: Observation
    checksum: Id
    assessment: Assessment
    refs: tuple[Id, ...]

    @property
    def ref(self) -> str:
        return "obs-" + self.checksum


class Run(UniqueJSON, BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: Id
    owner: Id
    request_id: Id
    request_hash: Id
    previous_run: Id | None = None
    profile: Id
    provider: Id
    provider_hash: Id
    plan: Plan
    generation: int
    created_at: Stamp
    deadline_at: Stamp
    version: int = 0
    status: Status = "QUEUED"
    reason: Id | None = None
    next_check_at: Stamp | None = None
    waits: int = 0
    records: dict[str, Record] = Field(default_factory=dict)
    gaps: dict[str, Id] = Field(default_factory=dict)
    pending: Scope | None = None
    pending_phase: Literal["model", "read"] | None = None
    lease_until: Stamp | None = None
    calls: int = 0
    reads: int = 0
    reserved: int = 0
    tokens: int = 0
    unknown_usage: bool = False
    finding_ids: dict[str, str] = Field(default_factory=dict)
    unknown_actions: list[Id] = Field(default_factory=list)
    snapshot: dict | None = None

    def prerequisites_pass(self, check: Check, at: str | None = None) -> bool:
        for key in check.prerequisites:
            record = self.records.get(key)
            if not record or record.assessment.verdict != "PASS":
                return False
            if at is not None and not record.observation.observed_at <= at < record.observation.valid_until:
                return False
        return True

    def choose(self) -> Check | None:
        for c in self.plan.checks:
            if c.check_id in self.records or c.check_id in self.gaps:
                continue
            if self.prerequisites_pass(c):
                return c
        return None

    def accept(self, check: Check, observation: Observation, result: Assessment, now: str) -> None:
        scope = self.pending
        if not scope or self.pending_phase != "read" or scope.check_id != check.check_id:
            raise rejected("NO_PENDING_ACTION")
        observation.validate_for(scope, now)
        if any(record.observation.operation_run_id == observation.operation_run_id for record in self.records.values()):
            raise rejected("DUPLICATE_EVIDENCE")
        if not self.prerequisites_pass(check, observation.observed_at) or not self.prerequisites_pass(check, now):
            raise rejected("STALE_PRECONDITION")
        if check.precondition and result.verdict == "FAIL":
            result = result.model_copy(update={"verdict": "INCONCLUSIVE"})
        record = Record(
            observation=observation,
            checksum=digest(observation),
            assessment=result,
            refs=tuple(self.records[key].ref for key in check.prerequisites),
        )
        self.records[check.check_id] = record
        if result.verdict == "FAIL":
            self.finding_ids[check.check_id] = "finding-" + digest(
                [self.plan.project, self.plan.build, check.criterion, check.subject, check.rule, record.ref]
            )
        if result.verdict == "INCONCLUSIVE":
            self.gaps[check.check_id] = "EVIDENCE_INSUFFICIENT"

    def clear_pending(self) -> None:
        self.pending = None
        self.pending_phase = None
        self.lease_until = None

    def close_pending(self) -> None:
        if self.pending:
            if self.pending_phase == "model":
                self.unknown_usage = True
                reason = "MODEL_USAGE_UNKNOWN"
            else:
                self.unknown_actions.append(self.pending.call_id)
                reason = "READ_OUTCOME_UNKNOWN"
            self.gaps[self.pending.check_id] = reason
            self.clear_pending()

    def _validate_records(self) -> None:
        plan_ref = self.plan.ref
        for check in self.plan.checks:
            key = check.check_id
            record = self.records.get(key)
            if record and (
                digest(record.observation) != record.checksum
                or record.observation.run_id != self.run_id
                or record.observation.plan_ref != plan_ref
                or record.observation.subject != check.subject
                or record.observation.check_id != key
                or record.observation.operation != check.operation
                or record.observation.build != self.plan.build
                or record.observation.catalog != self.plan.catalog
                or not self.prerequisites_pass(check, record.observation.observed_at)
                or record.refs != tuple(self.records[dep].ref for dep in check.prerequisites)
            ):
                raise rejected("CORRUPT_EVIDENCE")

    def finish(self, now: str, reason: str | None = None, *, cancel: bool = False) -> None:
        if self.status in TERMINAL or self.status == "FINALIZING":
            return
        self._validate_records()
        self.close_pending()
        self.status = "FINALIZING"
        self.next_check_at = None
        self.reason = reason
        results = []
        failed = False
        missing = False
        findings = []
        for check in self.plan.checks:
            key = check.check_id
            record = self.records.get(key)
            if not record:
                self.gaps.setdefault(key, reason or "UNMET_DEPENDENCY")
            verdict = record.assessment.verdict if record else "INCONCLUSIVE"
            if check.mandatory:
                failed |= verdict == "FAIL"
                missing |= verdict == "INCONCLUSIVE" or key in self.gaps
            result = {
                "check_id": key,
                "criterion": check.criterion,
                "subject": check.subject,
                "mandatory": check.mandatory,
                "requirement": check.requirement,
                "expectation": check.expectation,
                "technique": check.technique,
                "operation": check.operation,
                "risk": check.risk,
                "verdict": verdict,
                "refs": [record.ref, *record.refs] if record else [],
                "gap": self.gaps.get(key),
            }
            if record:
                result.update(record.assessment.model_dump())
                result["observed_at"] = record.observation.observed_at
            results.append(result)
            if key in self.finding_ids:
                findings.append(
                    {
                        "finding_id": self.finding_ids[key],
                        "check_id": key,
                        "refs": result["refs"],
                        "result": "confirmed",
                        "hypothesis": check.risk,
                        "alternative": "Checked the target, subject, completeness and prerequisites.",
                        "next": "Review the evidence before attributing a cause. No automatic replay.",
                    }
                )
        status = "CANCELLED" if cancel else "BLOCKED" if missing or self.unknown_actions or reason else "COMPLETED"
        self.snapshot = {
            "schema": "qa.report/v1",
            "mode": self.plan.mode,
            "run_id": self.run_id,
            "previous_run": self.previous_run,
            "project": self.plan.project,
            "goal": self.plan.goal,
            "environment": self.plan.environment,
            "source": self.plan.source,
            "revision": self.plan.revision,
            "plan_ref": self.plan.ref,
            "build": self.plan.build,
            "catalog": self.plan.catalog,
            "policy": self.plan.policy,
            "profile": self.profile,
            "provider": self.provider,
            "provider_hash": self.provider_hash,
            "created_at": self.created_at,
            "deadline_at": self.deadline_at,
            "finished_at": now,
            "status": status,
            "verdict": "FAIL" if failed else "INCONCLUSIVE" if missing or reason else "PASS",
            "checks": results,
            "findings": findings,
            "gaps": self.gaps.copy(),
            "reason": reason,
            "usage": self.usage(),
            "unknown_actions": self.unknown_actions.copy(),
            "next": "Resolve the listed gaps in a new run."
            if missing or reason
            else "Review the confirmed findings."
            if failed
            else "No further observations required.",
        }

    def usage(self) -> dict:
        return {
            "reads": self.reads,
            "model_calls": self.calls,
            "known_tokens": self.tokens,
            "reserved_tokens": self.reserved,
            "meter_complete": not self.unknown_usage,
        }

    def public(self) -> dict:
        return {
            "mode": self.plan.mode,
            "project": self.plan.project,
            "run_id": self.run_id,
            "status": self.status,
            "version": self.version,
            "profile": self.profile,
            "deadline_at": self.deadline_at,
            "completed_checks": len(self.records),
            "total_checks": len(self.plan.checks),
            "reason": self.reason,
            "next_check_at": self.next_check_at,
            "usage": self.usage(),
            "verdict": self.snapshot["verdict"] if self.status in TERMINAL and self.snapshot else None,
            "gaps": self.gaps.copy(),
            "plan": [
                {
                    "id": c.check_id,
                    "prerequisites": list(c.prerequisites),
                    "risk": c.risk,
                    "operation": c.operation,
                    "subject": c.subject,
                }
                for c in self.plan.checks
            ],
        }
