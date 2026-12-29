import json
import random
from collections import Counter, defaultdict

import pytest
from pydantic import ValidationError

from qa_autonomous.experiments import Case, Label, Plan, Symptom, check_partitions
from qa_runtime.api import RuntimeFailure

from .samples import digest, study


def test_t20_schedule_is_replayable_balanced_and_blind():
    plan = study(size=4, repeats=3)
    before = random.getstate()
    jobs = plan.schedule()
    assert random.getstate() == before
    assert len({j.assignment_id for j in jobs}) == len(jobs) == 24
    assert Plan.model_validate_json(plan.model_dump_json()).schedule() == jobs
    assert len({j.setup.fixture_seed for j in jobs}) == 12
    assert Counter(j.setup.arm.name for j in jobs if j.setup.position == 1) == {"fern": 6, "moss": 6}
    for case in plan.cases:
        starters = [j.setup.arm.name for j in jobs if j.setup.unit == case.task_id and j.setup.position == 1]
        assert len(set(starters)) == 2
    with_seed = study(
        size=4, repeats=3, conditions=plan.conditions.model_copy(update={"model_seed_supported": True})
    ).schedule()
    assert all(j.setup.model_seed is not None for j in with_seed)
    assert [(j.setup.fixture_seed, j.setup.arm) for j in jobs] == [
        (j.setup.fixture_seed, j.setup.arm) for j in with_seed
    ]
    other = study(size=4, repeats=3, seed=135).schedule()
    assert [(a.setup.unit, a.setup.arm) for a in jobs] != [(a.setup.unit, a.setup.arm) for a in other]
    for left, right in zip(jobs[::2], jobs[1::2], strict=True):
        assert left.setup.model_dump(exclude={"position", "arm"}) == right.setup.model_dump(exclude={"position", "arm"})
        assert left.setup.arm != right.setup.arm
        assert left.setup.model_seed is None

    case = plan.cases[0]
    anomaly = Symptom(criterion="hidden-answer", subject="stem", discrepancy="dry", event="sample")
    label = Label(task_id=case.task_id, fixture_sha256=case.fixture_sha256, required=(anomaly,))
    assert "hidden-answer" not in plan.model_dump_json()
    for job in jobs:
        message = job.worker_input()
        assert set(message) == {"assignment_id", "tasks", "regime", "model_seed", "limits"}
        serialized = json.dumps(message)
        assert all(s not in serialized for s in ("hidden-answer", "family", case.build_sha256, "fern", "moss"))
        message["tasks"].clear()
        assert job.worker_input()["tasks"]
    with pytest.raises(ValidationError):
        Case(**case.model_dump(), label=label)


@pytest.mark.parametrize(("series", "expected"), [("E4", 21), ("E5", 420)])
def test_seven_teams_equal_inputs_and_pooled_batch_limits(series, expected):
    conditions = study().conditions.model_copy(update={"model_seed_supported": True})
    for regime in ("budget", "deadline"):
        plan = study(series, size=20, repeats=3, conditions=conditions, regime=regime)
        jobs = plan.schedule()
        assert len(jobs) == expected
        assert sum(len(job.setup.cases) for job in jobs) == 420
        assert {a.name: len(a.roles) for a in plan.arms} == {"A": 1, "A2": 2, "A2C": 2, "B": 3, "C": 3, "D": 3, "E": 4}
        blocks = defaultdict(list)
        for job in jobs:
            setup = job.setup
            blocks[setup.unit, setup.repeat].append(setup)
            limits = setup.conditions.limits
            assert setup.model_seed is not None
            assert limits.tokens == 500 * len(setup.cases)
            assert limits.calls == 8 * len(setup.cases)
            assert (limits.tool_slots, limits.cpu_millis, limits.memory_mib, limits.deadline_ms) == (2, 750, 512, 1000)
        for block in blocks.values():
            assert {a.arm for a in block} == set(plan.arms)
            assert len({a.cases for a in block}) == len({a.model_seed for a in block}) == 1
            assert [a.position for a in block] == list(range(1, 8))
        for arm in plan.arms:
            counts = Counter(j.setup.position for j in jobs if j.setup.arm == arm)
            assert max(counts.values()) - min(counts[i] for i in range(1, 8)) <= 1


@pytest.mark.parametrize("field", ["task_id", "family", "fixture_sha256"])
def test_related_tasks_never_cross_partitions_or_inflate_independent_units(field):
    first, second = study(size=2).cases
    related = second.model_copy(update={field: getattr(first, field)})
    check_partitions([first], [second])
    with pytest.raises(RuntimeFailure, match=field):
        study(split="holdout", development_cases=(first,), cases=(related,))
    with pytest.raises(RuntimeFailure, match=field):
        study(cases=(first, related))


def test_design_rejects_mixed_effects_ambiguous_conditions_and_illegal_controls():
    engine, team = study(), study("E5")
    fern, moss = engine.arms
    with pytest.raises(RuntimeFailure, match="two distinct engines"):
        study(arms=(fern, moss.model_copy(update={"engine": fern.engine})))
    with pytest.raises(RuntimeFailure, match="one worker"):
        study(arms=(fern, moss.model_copy(update={"roles": ("scout", "worker")})))
    with pytest.raises(RuntimeFailure, match="same engine"):
        study("E5", arms=(*team.arms[1:], team.arms[0].model_copy(update={"engine": "moss"})))
    with pytest.raises(RuntimeFailure, match="same role prompt bundle"):
        study("E5", arms=(*team.arms[1:], team.arms[0].model_copy(update={"prompt_sha256": digest("changed")})))
    with pytest.raises(RuntimeFailure, match="role mismatch"):
        study("E5", arms=(*team.arms[1:], team.arms[0].model_copy(update={"roles": ("worker", "hidden")})))
    with pytest.raises(RuntimeFailure, match="pinned model"):
        study(conditions=engine.conditions.model_copy(update={"model_revision": None}))
    with pytest.raises(RuntimeFailure, match="recorded"):
        study(conditions=engine.conditions.model_copy(update={"source": "analysis"}))
    with pytest.raises(RuntimeFailure, match="Repeated"):
        study(arms=(fern, fern))
    with pytest.raises(RuntimeFailure, match="two distinct planned arms"):
        study(primary=engine.primary.model_copy(update={"candidate": "fern"}))
    with pytest.raises(RuntimeFailure, match="development set"):
        study(split="holdout")
    with pytest.raises(RuntimeFailure, match="scored repeat"):
        study(scored_repeat=2)
    with pytest.raises(ValidationError):
        study(seed=True)
    with pytest.raises(ValidationError):
        study(cases=(engine.cases[0].model_copy(update={"fixture_sha256": digest("fern")[:-1]}),))
