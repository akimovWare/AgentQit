"""Reproducible, label-free schedules for offline engine and team comparisons."""

from __future__ import annotations

import hashlib
import random
from collections import defaultdict
from collections.abc import Iterable
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qa_runtime.api import ExitCode, RuntimeFailure

Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Count = Annotated[int, Field(ge=0)]
Positive = Annotated[int, Field(gt=0)]
type Series = Literal["E3", "E4", "E5"]
type Regime = Literal["budget", "deadline"]
type Metric = Literal["autonomous", "recall", "target_ms"]


class Record(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        revalidate_instances="always",
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeFailure(ExitCode.INVALID_INPUT, "INVALID_EXPERIMENT", message)


class Case(Record):
    """Opaque references to a frozen input, including simulated faults and delays."""

    task_id: Name
    family: Name
    fixture_sha256: Digest
    build_sha256: Digest
    instruction_sha256: Digest
    ready_ms: Count = 0
    batch: Name = "batch"


def check_partitions(development: Iterable[Case], holdout: Iterable[Case]) -> None:
    """A renamed task, a related task and a reused fixture all contaminate a holdout."""
    known, fresh = tuple(development), tuple(holdout)
    for field in ("task_id", "family", "fixture_sha256"):
        previous = {getattr(case, field) for case in known}
        require(previous.isdisjoint(getattr(case, field) for case in fresh), f"Overlap across partitions by {field}")


class Limits(Record):
    tokens: Positive
    calls: Positive
    deadline_ms: Positive
    tool_slots: Positive
    cpu_millis: Positive
    memory_mib: Positive


class Conditions(Record):
    """One provider queue and time stratum. The grading digest also pins the timing target."""

    product: Name
    source: Literal["analysis", "replay"]
    model_alias: Name
    model_revision: Name | None
    model_seed_supported: bool
    period: Name
    queue: Name
    tools_sha256: Digest
    policy_sha256: Digest
    grading_sha256: Digest
    limits: Limits


class Arm(Record):
    name: Name
    engine: Name
    prompt_sha256: Digest
    roles: tuple[Name, ...] = ("worker",)


_TEAMS = {
    "A": ("worker",),
    "A2": ("analyst", "worker"),
    "A2C": ("coordinator", "worker"),
    "B": ("independent-1", "independent-2", "independent-3"),
    "C": ("analyst", "worker", "reviewer"),
    "D": ("coordinator", "worker-1", "worker-2"),
    "E": ("coordinator", "worker-1", "worker-2", "worker-3"),
}


def team_arms(engine: str, prompt_sha256: str) -> tuple[Arm, ...]:
    """Use a versioned prompt bundle and the same engine for the seven team layouts."""
    return tuple(Arm(name=k, engine=engine, prompt_sha256=prompt_sha256, roles=v) for k, v in _TEAMS.items())


class Contrast(Record):
    baseline: Name
    candidate: Name
    metric: Metric


class Setup(Record):
    """The controller records these conditions independently for every execution."""

    experiment_id: Name
    series: Series
    regime: Regime
    unit: Name
    repeat: Positive
    position: Positive
    fixture_seed: Count
    model_seed: Count | None
    conditions: Conditions
    cases: tuple[Case, ...]
    arm: Arm


class Assignment(Record):
    assignment_id: Digest
    setup: Setup

    def worker_input(self) -> dict:
        """Only this projection goes to the worker, alongside the permitted fixture content."""
        return {
            "assignment_id": self.assignment_id,
            "tasks": [case.task_id for case in self.setup.cases],
            "regime": self.setup.regime,
            "limits": self.setup.conditions.limits.model_dump(),
            "model_seed": self.setup.model_seed,
        }


class Plan(Record):
    experiment_id: Name
    series: Series
    regime: Regime
    seed: Count
    conditions: Conditions
    cases: tuple[Case, ...]
    arms: tuple[Arm, ...]
    primary: Contrast
    repeats: Positive = 3
    scored_repeat: Positive = 1
    split: Literal["development", "holdout"] = "development"
    development_cases: tuple[Case, ...] | None = None

    @model_validator(mode="after")
    def _check_design(self) -> Self:
        require(bool(self.cases), "A plan needs at least one case")
        for field in ("task_id", "family", "fixture_sha256"):
            require(len({getattr(c, field) for c in self.cases}) == len(self.cases), f"Repeated {field} in analysis")
        if self.split == "holdout":
            require(self.development_cases is not None, "Declare the development set before using a holdout")
            check_partitions(self.development_cases or (), self.cases)
        require(self.scored_repeat <= self.repeats, "The scored repeat is outside the plan")
        names = {a.name for a in self.arms}
        require(len(names) == len(self.arms), "Repeated arm name")
        self.check_contrast(self.primary)
        engines = {a.engine for a in self.arms}
        if self.series == "E3":
            require(self.conditions.source == "replay", "Engine comparisons require recorded observations")
            require(self.conditions.model_revision is not None, "Engine pairs require a pinned model revision")
            require(len(self.arms) == len(engines) == 2, "Engine comparisons require two distinct engines")
            require(all(a.roles == ("worker",) for a in self.arms), "Engine comparisons require one worker")
        else:
            require(len(engines) == 1, "A team comparison must keep the same engine")
            require(len({a.prompt_sha256 for a in self.arms}) == 1, "Team arms must use the same role prompt bundle")
            require(all(_TEAMS.get(a.name) == a.roles for a in self.arms), "Unknown team or role mismatch")
        return self

    def check_contrast(self, contrast: Contrast) -> None:
        pair = {contrast.baseline, contrast.candidate}
        require(len(pair) == 2 and pair <= {a.name for a in self.arms}, "Select two distinct planned arms")

    def schedule(self) -> tuple[Assignment, ...]:
        """Randomize blocks and rotate a shuffled arm order through every start position."""
        rng = random.Random(self.seed)
        fixtures = random.Random(f"fixtures:{self.seed}")
        model = random.Random(f"model:{self.seed}")
        units: dict[str, list[Case]] = defaultdict(list)
        for case in self.cases:
            units[case.batch if self.series == "E4" else case.task_id].append(case)
        fingerprint = hashlib.sha256(self.model_dump_json().encode()).hexdigest()
        arms = list(self.arms)
        rng.shuffle(arms)
        offsets = {unit: i for i, unit in enumerate(rng.sample(list(units), len(units)))}
        # Continue a partial rotation across repeats. After an exact multiple, move
        # each unit one position so it cannot always start with the same arm.
        stride = len(units) % len(arms) or 1
        jobs = []
        for repeat in range(1, self.repeats + 1):
            for unit in rng.sample(list(units), len(units)):
                cases = tuple(fixtures.sample(units[unit], len(units[unit])))
                conditions = self.conditions
                if self.series == "E4":
                    limits = conditions.limits
                    pooled = limits.model_copy(
                        update={"tokens": limits.tokens * len(cases), "calls": limits.calls * len(cases)}
                    )
                    conditions = conditions.model_copy(update={"limits": pooled})
                fixture_seed = fixtures.getrandbits(32)
                model_seed = model.getrandbits(32) if conditions.model_seed_supported else None
                shift = (offsets[unit] + (repeat - 1) * stride) % len(arms)
                for position, arm in enumerate(arms[shift:] + arms[:shift], 1):
                    setup = Setup(
                        experiment_id=self.experiment_id,
                        series=self.series,
                        regime=self.regime,
                        unit=unit,
                        repeat=repeat,
                        position=position,
                        fixture_seed=fixture_seed,
                        model_seed=model_seed,
                        conditions=conditions,
                        cases=cases,
                        arm=arm,
                    )
                    key = f"{fingerprint}:{len(jobs)}".encode()
                    jobs.append(Assignment(assignment_id=hashlib.sha256(key).hexdigest(), setup=setup))
        return tuple(jobs)
