"""Imaginary greenhouse controllers and observations."""

from hashlib import sha256

from qa_autonomous.experiments import (
    Answer,
    Arm,
    Case,
    Charge,
    Conditions,
    Contrast,
    Cost,
    Label,
    Limits,
    Plan,
    Review,
    Run,
    Timing,
    Usage,
    team_arms,
)


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def study(series="E3", size=1, repeats=1, metric="autonomous", **options):
    cases = tuple(
        Case(
            task_id=f"tray-{i}",
            family=f"family-{i}",
            fixture_sha256=digest(f"tray-content-{i}"),
            build_sha256=digest("greenhouse-controller"),
            instruction_sha256=digest(f"Read tray {i} humidity"),
            ready_ms=10 * i,
        )
        for i in range(size)
    )
    arms = (
        tuple(Arm(name=k, engine=f"{k}-v1", prompt_sha256=digest(k)) for k in ("fern", "moss"))
        if series == "E3"
        else team_arms("fern-v1", digest("greenhouse-roles"))
    )
    params = dict(
        experiment_id="greenhouse",
        series=series,
        regime="budget",
        seed=241,
        repeats=repeats,
        cases=cases,
        arms=arms,
        primary=Contrast(baseline=arms[0].name, candidate=arms[1].name, metric=metric),
        conditions=Conditions(
            product="greenhouse",
            source="replay",
            model_alias="midge",
            model_revision="midge-v3",
            model_seed_supported=False,
            period="spring",
            queue="sunrise",
            tools_sha256=digest("light-and-water"),
            policy_sha256=digest("read-only"),
            grading_sha256=digest("all-trays"),
            limits=Limits(tokens=500, calls=8, deadline_ms=1000, tool_slots=2, cpu_millis=750, memory_mib=512),
        ),
    )
    return Plan(**(params | options))


def clean_records(plan):
    labels = [Label(task_id=c.task_id, fixture_sha256=c.fixture_sha256) for c in plan.cases]
    runs, reviews = [], []
    for job in plan.schedule():
        answers = []
        for case in job.setup.cases:
            refs = (f"sensor-{case.task_id}",)
            answers.append(
                Answer(task_id=case.task_id, state="COMPLETED", verdict="PASS", manual_steps=0, observations=refs)
            )
            reviews.append(
                Review(
                    assignment_id=job.assignment_id, task_id=case.task_id, complete_and_correct=True, verified_refs=refs
                )
            )
        call = Charge(call_id="call", role=job.setup.arm.roles[0], purpose="work", input_tokens=7, output_tokens=3)
        runs.append(
            Run(
                assignment_id=job.assignment_id,
                actual=job.setup,
                answers=tuple(answers),
                timing=Timing(
                    first_ms=200, target_ms=500, report_ms=700, queue_ms=100, wait_ms=25, worker_ms=575, human_ms=0
                ),
                usage=Usage(
                    calls=(call,),
                    ledger_complete=True,
                    cost=Cost(micros=100, unit="credit", tariff="spring"),
                    cpu_ms=50,
                    memory_mib_ms=200,
                ),
            )
        )
    return runs, labels, reviews
