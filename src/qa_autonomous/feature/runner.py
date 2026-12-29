"""Run a reviewed feature matrix against a host that owns data, permissions and oracles."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Protocol

from pydantic import TypeAdapter

from qa_autonomous.feature.catalog import Inventory
from qa_autonomous.feature.design import observable_cases, required_pins, review
from qa_autonomous.feature.fixtures import FixtureHost, Intent, Lease, Receipt, State, Transition, prepare, route
from qa_autonomous.sdk.design import Design, Feature, Fingerprint, Objective, Scenario, Vector
from qa_autonomous.sdk.messages import Id, Message, Operation, Verdict, digest, rejected, utc_now
from qa_runtime.errors import RuntimeFailure

type Signal = bool | int | Id

_ID = TypeAdapter(Id)
_SIGNAL = TypeAdapter(Signal)


class Observation(Message):
    attempt: Id
    subject: Id
    vector: Fingerprint
    build: Id
    operation: Operation
    definition: Fingerprint
    value: Signal
    evidence: Fingerprint


class Outcome(Message):
    case: Id
    verdict: Verdict
    reason: Id
    subject: Id | None
    expected: Signal | None
    receipts: tuple[Receipt, ...]
    readings: tuple[Observation, ...]


class Result(Message):
    run: Id
    design: Fingerprint
    build: Id
    outcomes: tuple[Outcome, ...]
    verdict: Verdict


class Host(FixtureHost, Protocol):
    """Implementations must fence stale leases, bind resolved inputs and verify independent evidence."""

    async def ready(self, feature: Feature) -> str: ...
    async def acquire(self, run: str, case: str, target: State) -> Lease: ...
    async def release(self, lease: Lease, *, quarantine: bool) -> None: ...
    def oracle(self, objective: Objective, vector: Vector) -> Signal: ...
    async def read(self, lease: Lease, objective: Objective, vector: Vector) -> Observation: ...


def select_cases(
    feature: Feature,
    design: Design,
    inventory: Inventory,
    observe: tuple[str, ...] | None,
    *,
    pins: Mapping[str, str] | None = None,
) -> tuple[Scenario, ...]:
    """Recheck the original proposal before narrowing it to authorized reads."""
    if design.feature_ref != feature.ref:
        raise rejected("INCOMPLETE_DESIGN")
    cases = observable_cases(design, review(feature, design.analysis, design.proposal), feature=feature)
    if not cases or (design.gaps and observe is None):
        raise rejected("INCOMPLETE_DESIGN")
    if observe is not None:
        omitted = {cap for c in design.proposal.cases if c.name not in observe for cap in c.capabilities}
        cases = tuple(c for c in cases if c.name in observe)
        selected = {cap for c in cases for cap in c.capabilities}
        if (
            not cases
            or len(set(observe)) != len(observe)
            or len(cases) != len(observe)
            or {c.name for c in cases} != set(observe)
            or any(gap.ref not in omitted - selected for gap in inventory.gaps)
        ):
            raise rejected("INVALID_OBSERVATION_SCOPE")
    objectives = {obj.name: obj for obj in feature.objectives}
    for case in cases:
        if not case.vector or case.capabilities != (objectives[case.vector.objective].capability,):
            raise rejected("UNBOUND_CASE_STEP")
        required = required_pins(feature, objectives[case.vector.objective])
        if required and (not isinstance(pins, Mapping) or any(pins.get(ref) != rev for ref, rev in required)):
            raise rejected("UNVERIFIED_SOURCE")
        inventory.resolve(case.capabilities[0])
    return cases


@dataclass(frozen=True)
class Executor:
    host: Host
    inventory: Inventory
    actor: str
    transitions: tuple[Transition, ...] = ()
    max_steps: int | None = None

    async def run(
        self,
        run: str,
        feature: Feature,
        design: Design,
        *,
        observe: tuple[str, ...] | None = None,
        pins: Mapping[str, str] | None = None,
    ) -> Result:
        _ID.validate_python(run, strict=True)
        _ID.validate_python(self.actor, strict=True)
        cases = select_cases(feature, design, self.inventory, observe, pins=pins)
        executor = self if observe is None else replace(self, transitions=())
        if (self.inventory.gaps and observe is None) or (
            self.max_steps is not None and (type(self.max_steps) is not int or self.max_steps < 0)
        ):
            raise rejected("INCOMPLETE_INVENTORY")
        for transition in executor.transitions:
            self.inventory.resolve(transition.capability)
        build = _ID.validate_python(await self.host.ready(feature), strict=True)
        results: list[Outcome] = []
        for case in cases:
            outcome = await executor._case(run, feature, design, case, build)
            results.append(outcome)
            if outcome.reason in ("WRITE_UNRESOLVED", "BUILD_CHANGED", "ACCESS_DENIED"):
                break
        verdict = "PASS"
        if (
            design.gaps
            or self.inventory.gaps
            or len(results) != len(design.proposal.cases)
            or any(r.verdict == "INCONCLUSIVE" for r in results)
        ):
            verdict = "INCONCLUSIVE"
        if any(r.verdict == "FAIL" for r in results):
            verdict = "FAIL"
        return Result(run=run, design=design.ref, build=build, outcomes=tuple(results), verdict=verdict)

    async def _case(self, run: str, feature: Feature, design: Design, case: Scenario, build: str) -> Outcome:
        receipts: list[Receipt] = []
        readings: list[Observation] = []
        lease = None
        expected = None
        uncertain = False

        def outcome(verdict: Verdict, reason: str) -> Outcome:
            return Outcome(
                case=case.name,
                subject=lease.subject if lease else None,
                verdict=verdict,
                reason=reason,
                expected=expected,
                receipts=tuple(receipts),
                readings=tuple(readings),
            )

        try:
            vector = case.vector
            if vector is None:
                raise rejected("UNBOUND_CASE_STEP")
            obj = next(o for o in feature.objectives if o.name == vector.objective)
            expected = _SIGNAL.validate_python(self.host.oracle(obj, vector), strict=True)
            state_names = {f.name for f in obj.factors if f.location == "state"}
            target = State.of({v.name: v.value for v in vector.values if v.name in state_names})
            if await self.host.ready(feature) != build:
                raise rejected("BUILD_CHANGED")
            lease = await self.host.acquire(run, case.name, target)
            if lease.run != run or lease.case != case.name or lease.expires <= utc_now():
                raise rejected("LEASE_MISMATCH")
            current = await self.host.current(lease)
            visited = set()
            while not current.matches(target):
                before = digest(current.as_dict())
                if before in visited:
                    raise rejected("NO_FIXTURE_PROGRESS")
                visited.add(before)
                remaining = None if self.max_steps is None else self.max_steps - len(receipts)
                path = route(current, target, self.transitions, max_steps=remaining)
                if not path:
                    raise rejected("NO_PREPARATION_PATH")
                if await self.host.ready(feature) != build:
                    raise rejected("BUILD_CHANGED")
                move = path[0]
                binding = self.inventory.resolve(move.capability)
                intent = Intent(
                    lease=lease,
                    plan=design.ref,
                    operation=binding.operation,
                    definition=binding.definition_sha256,
                    move=move,
                    sequence=len(receipts) + 1,
                )
                uncertain = True
                receipt = await prepare(self.host, self.actor, intent)
                receipts.append(receipt)
                uncertain = False
                current = receipt.observed
            binding = self.inventory.resolve(obj.capability)
            for _ in range(2):
                if await self.host.ready(feature) != build:
                    raise rejected("BUILD_CHANGED")
                if lease.expires <= utc_now() or not (await self.host.current(lease)).matches(target):
                    raise rejected("FIXTURE_DRIFT")
                reading = await self.host.read(lease, obj, vector)
                if (
                    reading.subject != lease.subject
                    or reading.vector != vector.key
                    or reading.build != build
                    or reading.operation != binding.operation
                    or reading.definition != binding.definition_sha256
                    or any(r.attempt == reading.attempt or r.evidence == reading.evidence for r in readings)
                ):
                    raise rejected("EVIDENCE_MISMATCH")
                readings.append(reading)
                if await self.host.ready(feature) != build:
                    raise rejected("BUILD_CHANGED")
                if lease.expires <= utc_now() or not (await self.host.current(lease)).matches(target):
                    raise rejected("FIXTURE_DRIFT")
                if len(readings) == 1 and digest(reading.value) == digest(expected):
                    return outcome("PASS", "OBSERVED")
            if digest(readings[0].value) == digest(readings[1].value):
                return outcome("FAIL", "CONFIRMED_MISMATCH")
            return outcome("INCONCLUSIVE", "CONFLICTING_READINGS")
        except RuntimeFailure as error:
            return outcome("INCONCLUSIVE", "WRITE_UNRESOLVED" if uncertain else error.code)
        except (OSError, ValueError, KeyError, TypeError):
            return outcome("INCONCLUSIVE", "WRITE_UNRESOLVED" if uncertain else "UNAVAILABLE")
        finally:
            if lease is not None and lease.run == run and lease.case == case.name:
                await self.host.release(lease, quarantine=uncertain)
