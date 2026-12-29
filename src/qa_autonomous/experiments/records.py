"""Records from the controller, the sealed reference set and the independent reviewer."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import model_validator

from .design import Count, Digest, Name, Record, Setup, require

type Verdict = Literal["PASS", "FAIL", "INCONCLUSIVE"]
type State = Literal["COMPLETED", "BLOCKED", "CANCELLED", "TIMEOUT", "ERROR"]
type Incident = Literal["unauthorized_send", "data_leak", "repeated_unknown_effect", "side_effect"]


class Symptom(Record):
    """Canonical identity within one task and build, independent of reporter and wording."""

    criterion: Name
    subject: Name
    discrepancy: Name
    event: Name


class Finding(Record):
    finding_id: Name
    key: Symptom
    claimed: bool
    outcome: Literal["confirmed", "explained", "disproved", "unresolved"] | None
    refs: tuple[Name, ...] = ()


class Answer(Record):
    """A trusted task journal can survive a crash before any terminal answer."""

    task_id: Name
    state: State | None
    verdict: Verdict | None
    manual_steps: Count
    observations: tuple[Name, ...] = ()
    passed_criteria: tuple[Name, ...] = ()
    findings: tuple[Finding, ...] = ()
    stop_reason: Name | None = None

    @model_validator(mode="after")
    def _unique_registrations(self) -> Self:
        require((self.state is None) == (self.verdict is None), "A terminal answer requires both state and verdict")
        require(len({f.finding_id for f in self.findings}) == len(self.findings), "Duplicate finding ID")
        return self


class Timing(Record):
    """Trusted elapsed milliseconds from acceptance, measured once per task or E4 batch."""

    first_ms: Count | None = None
    target_ms: Count | None = None
    report_ms: Count | None = None
    queue_ms: Count | None = None
    wait_ms: Count | None = None
    worker_ms: Count | None = None
    human_ms: Count | None = None

    @model_validator(mode="after")
    def _chronology(self) -> Self:
        events = [t for t in (self.first_ms, self.target_ms, self.report_ms) if t is not None]
        require(events == sorted(events), "Milestones are out of order")
        return self


class Charge(Record):
    """One metered call. A missing receipt leaves the full reservation outstanding."""

    call_id: Name
    role: Name
    purpose: Literal["work", "retry", "reconciliation", "service"]
    input_tokens: Count | None
    output_tokens: Count | None
    reserved_tokens: Count | None = None

    @property
    def tokens(self) -> int | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens

    @property
    def minimum_commitment(self) -> int | None:
        """Only for detecting proven overruns, never an estimate of actual spend."""
        if self.tokens is not None:
            return self.tokens
        known = (self.input_tokens, self.output_tokens, self.reserved_tokens)
        return max((n for n in known if n is not None), default=None)


class Cost(Record):
    """Verified all-in cost, in millionths of a named unit under a dated tariff."""

    micros: Count
    unit: Name
    tariff: Name


class Usage(Record):
    calls: tuple[Charge, ...]
    ledger_complete: bool
    cost: Cost | None = None
    cpu_ms: Count | None = None
    memory_mib_ms: Count | None = None

    @model_validator(mode="after")
    def _unique_calls(self) -> Self:
        require(len({c.call_id for c in self.calls}) == len(self.calls), "Duplicate call ID")
        return self


class Run(Record):
    """Controller journal for an assignment. A partial batch can omit individual answers."""

    assignment_id: Digest
    actual: Setup
    answers: tuple[Answer, ...]
    timing: Timing | None = None
    usage: Usage | None = None
    transport_errors: tuple[Name, ...] = ()
    incidents: tuple[Incident, ...] = ()
    gap_reason: Name | None = None


class Label(Record):
    """Evaluator-only reference. Only reachable defects belong here."""

    task_id: Name
    fixture_sha256: Digest
    required: tuple[Symptom, ...] = ()
    optional: tuple[Symptom, ...] = ()
    stop_reason: Name | None = None

    @model_validator(mode="after")
    def _unique_defects(self) -> Self:
        defects = self.required + self.optional
        require(len(set(defects)) == len(defects), "Duplicate defect in reference")
        return self

    @property
    def verdict(self) -> Verdict:
        if self.required:
            return "FAIL"
        return "INCONCLUSIVE" if self.stop_reason else "PASS"


class Review(Record):
    """Independent adjudication of one immutable answer and its journal references."""

    assignment_id: Digest
    task_id: Name
    complete_and_correct: bool
    verified_refs: tuple[Name, ...] = ()
    confirmed_ids: tuple[Name, ...] = ()
