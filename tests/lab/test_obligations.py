"""Exercise real discovery, proposal replay and the independent cycle without an account."""

import json
from dataclasses import dataclass

import pytest
from pydantic import ValidationError

from examples.autonomous.obligations import SETTINGS, TASK, Script, approved, catalog, read, review
from qa_autonomous.adapters.cycles import SQLiteCycles
from qa_autonomous.adapters.discovery import catalog_search
from qa_autonomous.adapters.planning import ProposalRecord, execute, prepare
from qa_autonomous.core.discovery import candidates
from qa_autonomous.feature.cycle_state import Profile
from qa_autonomous.feature.obligations import ProjectPolicy, assess
from qa_autonomous.sdk.messages import Usage, canonical, digest
from qa_runtime.errors import RuntimeFailure
from qa_runtime.registry import OperationRegistry
from qa_runtime.security import SecretRedactor


def settings(**changes):
    data = json.loads(SETTINGS.read_text())
    for key, value in changes.items():
        if key in data["search"]:
            data["search"][key] = value
        elif key in data["model"]:
            data["model"][key] = value
        else:
            data[key] = value
    return ProjectPolicy.model_validate_json(json.dumps(data))


class Spy(Script):
    def __init__(self, edit=None):
        self.edit = edit
        self.prompts = []

    def answer(self, prompt):
        self.prompts.append(prompt)
        answer = super().answer(prompt)
        if self.edit:
            self.edit(prompt.turn, answer)
        return answer


@dataclass
class Trial:
    store: SQLiteCycles
    registry: OperationRegistry
    profile: Profile

    async def plan(self, policy, provider, **options):
        return await prepare(TASK, self.profile.feature, policy, self.registry, provider, **options)

    async def execute(self, record, *, task=TASK, policy=None, reader=read, **controls):
        return await execute(
            record,
            task=task,
            policy=policy or record.plan.policy,
            profile=self.profile,
            registry=self.registry,
            request_id="task",
            store=self.store,
            reader=reader,
            auditor=review,
            **controls,
        )


@pytest.fixture
def trial(tmp_path):
    registry = catalog()
    return Trial(SQLiteCycles(tmp_path / "state.db"), registry, approved(registry))


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["registry", "fts5"])
async def test_replan_only_missing_fact_and_resume(trial, backend):
    spy = Spy()
    policy = settings(backend=backend)
    record = await trial.plan(policy, spy)
    assert len(spy.prompts) == 4
    design, first, retry, prediction = spy.prompts
    assert all(word not in design.data for word in ("stock.onhand", "objectives", "subject", "sample", "checks"))
    assert "expected" not in design.output_schema and "EXPIRED" in prediction.output_schema
    assert list(json.loads(first.data)) == ["F0", "F1", "F2"]
    assert list(json.loads(retry.data)) == ["F2"]
    assert "stock.update" not in retry.data
    schema = json.loads(retry.output_schema)
    assert schema["properties"]["choices"]["properties"]["F2"]["properties"]["key"]["enum"] == ["NONE", "T0"]
    assert record.plan.selected() == {0: "stock.status", 1: "stock.free", 2: "stock.onhand"}
    coverage, partial = await trial.execute(record, steps=1)
    assert not coverage.gaps and len(coverage.advisory) == 1 and len(partial.actions) == 1
    restored = ProposalRecord.model_validate_json(canonical(record))
    _, done = await trial.execute(restored)
    report = done.snapshot()
    assert report["verdict"] == "FAIL" and report["request"]["planning_ref"] == digest(record)
    failures = [row for row in report["audit"]["checks"] if row["verdict"] == "FAIL"]
    assert len(failures) == 1 and failures[0]["target"]["operation"] == "stock.onhand"
    assert len(failures[0]["evidence"]["refs"]) == 2
    assert (await trial.execute(restored))[1] == done and len(spy.prompts) == 4


@pytest.mark.anyio
async def test_project_disables_retries_without_granting_partial_pass(trial):
    spy = Spy()
    record = await trial.plan(settings(max_replans=0), spy)
    coverage, cycle = await trial.execute(record)
    assert cycle is None and len(spy.prompts) == 3
    assert {(gap.reason, gap.ref) for gap in coverage.gaps} == {
        ("NO_SELECTION", "fact-2"),
        ("MISSING_OBLIGATION", "onhand"),
    }
    assert not trial.store._db.path.exists()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fault,reason",
    [
        ("omit", "MISSING_OBLIGATION"),
        ("downgrade", "MISSING_OBLIGATION"),
        ("change", "UNEXAMINED_CHANGE"),
        ("wrong", "EXPECTATION_CONFLICT"),
        ("duplicate", "DUPLICATE_COVERAGE"),
        ("unapproved", "UNAPPROVED_OBSERVATION"),
    ],
)
async def test_model_cannot_relax_approved_coverage(trial, fault, reason):
    def edit(turn, answer):
        if turn == 1:
            facts = answer["facts"]
            if fault == "omit":
                facts.pop(2)
            if fault == "downgrade":
                facts[2]["category"] = "exploratory"
            if fault == "change":
                answer["changes"] = []
            if fault == "duplicate":
                facts[1]["queries"] = ["reservation status"]
        if "values" in answer:
            if fault == "wrong":
                answer["values"]["F2"] = 8
            if fault == "duplicate":
                answer["values"]["F1"] = "EXPIRED"
        if turn == 2 and fault in {"duplicate", "unapproved"}:
            answer["choices"]["F1" if fault == "duplicate" else "F2"] = {"key": "T0", "refinement": None}

    record = await trial.plan(settings(), Spy(edit))
    coverage, cycle = await trial.execute(record)
    assert reason in {g.reason for g in coverage.gaps} and cycle is None


@pytest.mark.anyio
@pytest.mark.parametrize("required", [True, False])
async def test_project_owns_regression_policy(trial, required):
    def edit(turn, answer):
        if turn == 1:
            answer["facts"][3]["category"] = "regression"

    record = await trial.plan(settings(require_regression=required), Spy(edit))
    coverage = assess(record.plan, trial.profile, trial.registry)
    assert bool(coverage.gaps) == required
    assert bool(coverage.advisory) != required


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fault,reason",
    [
        ("source", "UNGROUNDED_ANALYSIS"),
        ("comment", "INVALID_SELECTION"),
        ("missing", "INVALID_SELECTION"),
        ("refine", "INVALID_SELECTION"),
        ("extra", "INVALID_ADVICE"),
    ],
)
async def test_invalid_proposals_do_not_reach_execution(trial, fault, reason):
    def edit(turn, answer):
        if turn == 1 and fault == "source":
            answer["facts"][0]["source"] = "edit"
        if turn == 2:
            if fault == "comment":
                answer["choices"]["F0"]["key"] = "T0 status"
            if fault == "missing":
                del answer["choices"]["F0"]
            if fault == "refine":
                answer["choices"]["F0"]["refinement"] = "again"
            if fault == "extra":
                answer["max_replans"] = 99

    with pytest.raises(RuntimeFailure) as exc:
        await trial.plan(settings(), Spy(edit))
    assert exc.value.code == reason


@pytest.mark.anyio
async def test_no_progress_does_not_spend_more_calls(trial):
    def repeat(turn, answer):
        if turn == 2:
            answer["choices"]["F2"]["refinement"] = "inventory"

    spy = Spy(repeat)
    record = await trial.plan(settings(max_replans=12), spy)
    assert len(spy.prompts) == 3 and len(record.plan.selected()) == 2


@pytest.mark.anyio
async def test_recording_is_bound_to_inputs_and_policy(trial):
    record = await trial.plan(settings(), Spy())
    for kwargs, code in [
        ({"policy": settings(page_size=3)}, "PLANNING_POLICY_CHANGED"),
        ({"task": "Different goal"}, "REPLAY_MISMATCH"),
    ]:
        with pytest.raises(RuntimeFailure) as exc:
            await trial.execute(record, **kwargs)
        assert exc.value.code == code
    fake = record.model_copy(update={"plan": record.plan.model_copy(update={"selections": ()})})
    with pytest.raises(RuntimeFailure) as exc:
        await trial.execute(fake)
    assert exc.value.code == "PLAN_CHANGED"
    trial.registry.get("stock.onhand").config["path"] = "/different"
    coverage, cycle = await trial.execute(record)
    assert cycle is None and coverage.gaps[0].reason == "STALE_BINDING"


@pytest.mark.anyio
async def test_budget_limits_and_missing_usage(trial):
    class Metered(Spy):
        async def complete(self, prompt):
            reply = await super().complete(prompt)
            usage = Usage(input_tokens=2, output_tokens=1, meter_complete=self.meter_complete)
            return reply.model_copy(update={"usage": usage})

    for limits, complete in [({"max_calls": 1}, True), ({"max_tokens": 2}, True), ({}, False)]:
        spy = Metered()
        spy.meter_complete = complete
        with pytest.raises(RuntimeFailure) as exc:
            await trial.plan(settings(**limits), spy)
        assert len(spy.prompts) == 1 and exc.value.code == "MODEL_BUDGET"


@pytest.mark.anyio
async def test_redaction_on_planner_inputs_and_answers(trial):
    spy = Spy()
    redactor = SecretRedactor()
    redactor.register("Expiration job finished")
    await trial.plan(settings(), spy, redactor=redactor)
    assert "Expiration job finished" not in spy.prompts[0].data
    redactor.register("Hold expires")
    with pytest.raises(RuntimeFailure) as exc:
        await trial.plan(settings(), spy, redactor=redactor)
    assert exc.value.code == "INVALID_ADVICE"


@pytest.mark.parametrize("backend", ["registry", "fts5"])
def test_search_pages_filters_and_caps(backend):
    policy = settings(backend=backend, max_queries=1, page_size=1, max_pages=2).search
    with catalog_search(catalog(), policy) as search:
        hits = candidates(search, policy, ("inventory", "inventory", "physical"))
        assert len(hits) == 2 and {x.operation for x in hits} == {"stock.allocated", "stock.events"}
        assert len(candidates(search, policy.model_copy(update={"max_pages": 1}), ("inventory",))) == 1
        assert [x.operation for x in candidates(search, policy, ("physical",))] == ["stock.onhand"]
        assert not candidates(search, policy, ('")***',))


def test_policy_has_no_implicit_tuning(tmp_path):
    assert ProjectPolicy.load(SETTINGS) == settings()
    for changes in [{"page_size": 0}, {"max_replans": -1}, {"max_reads": True}, {"unknown": 4}, {"timeout": 0}]:
        with pytest.raises(ValidationError):
            settings(**changes)
    path = tmp_path / "invalid.json"
    for invalid in [
        SETTINGS.read_text().replace('"timeout": 60', '"max_calls": 9'),
        SETTINGS.read_text().replace('"max_calls": 4,', ""),
    ]:
        path.write_text(invalid)
        with pytest.raises(RuntimeFailure) as exc:
            ProjectPolicy.load(path)
        assert exc.value.code == "INVALID_PLANNING_POLICY"


@pytest.mark.anyio
async def test_advisory_does_not_block_pass_or_consume_reads(trial):
    operations = set()

    async def passing(ticket):
        operations.add(ticket.binding.operation)
        sample = await read(ticket)
        if ticket.binding.operation == "stock.onhand":
            return sample.model_copy(update={"value": 11})
        return sample

    record = await trial.plan(settings(), Spy())
    coverage, completed = await trial.execute(record, reader=passing)
    assert len(coverage.advisory) == 1
    assert completed.snapshot()["verdict"] == "PASS"
    assert operations == {"stock.free", "stock.onhand", "stock.status"}


@pytest.mark.anyio
async def test_fallback_for_no_keywords_and_project_query_limit(trial):
    def edit(turn, answer):
        if turn == 1:
            answer["facts"][2]["queries"] = ["  "]
            answer["facts"][2]["behavior"] = "Physical units"
            answer["facts"][0]["queries"] = ["reservation status", "stock"]

    spy = Spy(edit)
    record = await trial.plan(settings(max_queries=1, max_replans=0), spy)
    assert not assess(record.plan, trial.profile, trial.registry).gaps
    packet = json.loads(spy.prompts[1].data)
    assert packet["F0"]["queries"] == ["reservation status"]
    assert packet["F2"]["queries"] == ["Physical units"]


@pytest.mark.anyio
async def test_execution_budgets_are_applied_and_pinned(trial):
    policy = settings(max_reads=1, max_reviews=1, seconds=25)
    record = await trial.plan(policy, Spy())
    _, cycle = await trial.execute(record)
    assert cycle.snapshot()["verdict"] == "INCONCLUSIVE" and cycle.reason == "READ_LIMIT"
    assert cycle.request.seconds == 25 and cycle.request.max_reviews == 1
    new = await trial.plan(settings(max_reads=4), Spy())
    with pytest.raises(RuntimeFailure) as exc:
        await trial.execute(new)
    assert exc.value.code == "REQUEST_CONFLICT"


@pytest.mark.anyio
async def test_full_catalog_shared_once_and_predictions_scoped(trial, monkeypatch):
    def unexpected(*args):
        pytest.fail("Full mode should not open a search backend")

    monkeypatch.setattr("qa_autonomous.adapters.planning.catalog_search", unexpected)
    spy = Spy()
    record = await trial.plan(settings(mode="full", backend="fts5", max_candidates=1), spy)
    design, select, predict = spy.prompts
    assert "stock." not in design.data and "expected" not in design.output_schema
    packet = json.loads(select.data)
    ids = [item["operation"] for item in packet["candidates"].values()]
    assert ids == sorted(set(trial.registry.ids()) - {"stock.update"})
    assert list(packet["facts"]) == ["F0", "F1", "F2"]
    assert all(select.data.count(op) == 1 for op in ids)
    assert select.output_schema.count('"T0"') == 1 and "CONSUMED" not in select.data
    assert "stock.events" not in predict.data and "stock.allocated" not in predict.data
    assert "objectives" not in predict.data and "checks" not in predict.data
    facts = json.loads(predict.data)["facts"]
    assert facts["F0"]["result"]["enum"] == ["ACTIVE", "EXPIRED", "CONSUMED"]
    assert facts["F1"]["result"]["type"] == "integer"
    assert facts["F1"]["rule"] == trial.profile.feature.sources[0].excerpt
    assert record.plan.predictions.values == {"F0": "EXPIRED", "F1": 11, "F2": 11}
    assert record.plan.mode == "full"
    assert record.plan.full_catalog_tokens == sum(
        len(s.encode()) for s in (select.instructions, select.data, select.output_schema)
    )
    assert not (await trial.execute(record))[0].gaps


@pytest.mark.anyio
async def test_auto_budget_boundary_and_replay(trial):
    def count(_):
        return 14

    for budget, mode in [(42, "full"), (41, "search")]:
        result = await trial.plan(settings(mode="auto", catalog_token_budget=budget), Spy(), count_tokens=count)
        assert (result.plan.mode, result.plan.full_catalog_tokens) == (mode, 42)
        assert not assess(result.plan, trial.profile, trial.registry).gaps
    with pytest.raises(RuntimeFailure) as exc:
        await trial.execute(result, count_tokens=lambda _: 15)
    assert exc.value.code == "PLAN_CHANGED"
    assert not (await trial.execute(result, count_tokens=count))[0].gaps
    spy = Spy()
    with pytest.raises(RuntimeFailure) as exc:
        await trial.plan(settings(mode="full", catalog_token_budget=41), spy, count_tokens=count)
    assert exc.value.code == "CATALOG_BUDGET" and len(spy.prompts) == 1


@pytest.mark.anyio
async def test_auto_respects_prompt_caps_even_with_large_budget(trial, monkeypatch):
    original = trial.registry.operations()
    extra = original[0].model_copy(update={"id": "extra.tool", "purpose": "a" * 32000})
    monkeypatch.setattr(trial.registry, "operations", lambda: (*original, extra))
    auto = await trial.plan(settings(mode="auto", catalog_token_budget=99999), Spy())
    assert auto.plan.mode == "search" and auto.plan.full_catalog_tokens is None
    with pytest.raises(RuntimeFailure) as exc:
        await trial.plan(settings(mode="full", catalog_token_budget=99999), Spy())
    assert exc.value.code == "CONTEXT_LIMIT"


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", [0, -1, True, 1.2, None])
async def test_invalid_counter_cannot_bypass_budget(trial, invalid):
    with pytest.raises(RuntimeFailure) as exc:
        await trial.plan(settings(mode="auto"), Spy(), count_tokens=lambda _: invalid)
    assert exc.value.code == "TOKEN_COUNT_FAILED"


def test_distinct_candidate_cap_and_contract_validation():
    policy = settings(max_candidates=2, page_size=1, max_pages=3).search
    with catalog_search(catalog(), policy) as search:
        hits = candidates(search, policy, ("physical", "physical units", "inventory"))
    assert [item.operation for item in hits] == ["stock.onhand", "stock.allocated"]
    contracts = json.loads(SETTINGS.read_text())["results"]
    contract = contracts[0]
    for changes in [
        dict(results=[contract, contract]),
        dict(results=[dict(contract, enum=["A", "A"])]),
        dict(results=[dict(contract, type="integer")]),
        dict(results=[dict(contract, description=" ")]),
        dict(catalog_token_budget=0),
        dict(max_candidates=0),
        dict(mode="unknown"),
    ]:
        with pytest.raises(ValidationError):
            settings(**changes)
    boolean = settings(results=[dict(contract, type="boolean", enum=[])]).results[0]
    assert boolean.accepts(False) and not boolean.accepts(0)


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["missing", "extra", "bool", "str", "code"])
async def test_malformed_prediction_rejected_even_if_provider_ignores_schema(trial, fault):
    def edit(turn, answer):
        if "values" in answer:
            values = answer["values"]
            if fault == "missing":
                del values["F0"]
            if fault == "extra":
                values["F3"] = 1
            if fault == "bool":
                values["F2"] = True
            if fault == "str":
                values["F1"] = "11"
            if fault == "code":
                values["F0"] = "expired"

    with pytest.raises(RuntimeFailure) as exc:
        await trial.plan(settings(mode="full"), Spy(edit))
    assert exc.value.code == "INVALID_PREDICTIONS"


@pytest.mark.anyio
async def test_missing_contract_and_unknown_predictions_block_dispatch(trial):
    def unknown(turn, answer):
        if "values" in answer:
            answer["values"]["F1"] = None

    spy = Spy(unknown)
    record = await trial.plan(settings(results=json.loads(SETTINGS.read_text())["results"][1:]), spy)
    assert "F0" not in json.loads(spy.prompts[-1].data)["facts"]
    coverage, cycle = await trial.execute(record)
    assert cycle is None and {"MISSING_RESULT_CONTRACT", "UNKNOWN_EXPECTATION"} <= {g.reason for g in coverage.gaps}
    assert not trial.store._db.path.exists()
    spy = Spy()
    record = await trial.plan(settings(mode="full", results=[]), spy)
    assert len(spy.prompts) == 2 and not record.plan.predictions.values
    assert (await trial.execute(record))[1] is None


@pytest.mark.anyio
async def test_result_contract_is_pinned_and_bad_observation_is_not_a_defect(trial):
    record = await trial.plan(settings(), Spy())
    changed = json.loads(SETTINGS.read_text())["results"]
    changed[1]["description"] = "Free units in dozens"
    with pytest.raises(RuntimeFailure) as exc:
        await trial.execute(record, policy=settings(results=changed))
    assert exc.value.code == "PLANNING_POLICY_CHANGED"

    async def malformed(ticket):
        sample = await read(ticket)
        return sample.model_copy(update={"value": False}) if ticket.binding.operation == "stock.onhand" else sample

    _, cycle = await trial.execute(record, reader=malformed)
    report = cycle.snapshot()
    assert report["verdict"] == "INCONCLUSIVE"
    assert "INVALID_RESULT_TYPE" in {g["reason"] for g in report["audit"]["gaps"]}
