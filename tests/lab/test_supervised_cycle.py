"""No model login, service credentials or network required."""

import asyncio
import json
from dataclasses import replace

import pytest

from examples.autonomous.decision_lab import Script, access, evaluate, orders, suite
from examples.autonomous.orders_cycle import review
from qa_autonomous.adapters.cycles import SQLiteCycles
from qa_autonomous.feature.advice import Limits
from qa_autonomous.feature.cycle import drive
from qa_autonomous.feature.cycle_state import Request
from qa_autonomous.feature.design import TableDesigner
from qa_autonomous.feature.supervisor import Supervisor
from qa_autonomous.sdk.completion import Recording, Replay
from qa_autonomous.sdk.messages import Usage, canonical
from qa_runtime.errors import RuntimeFailure
from qa_runtime.security import SecretRedactor


class Spy(Script):
    def __init__(self, fault=None):
        self.prompts = []
        self.fault = fault

    async def complete(self, prompt):
        self.prompts.append(prompt)
        reply = await super().complete(prompt)
        answer = json.loads(reply.answer)
        answer = self.fault(answer) if self.fault else answer
        usage = Usage(input_tokens=12, output_tokens=3, meter_complete=True)
        return reply.model_copy(update={"usage": usage, "answer": json.dumps(answer)})


def req(trial, key="test"):
    return Request(schema="qa.cycle/v1", project=trial.profile.project, goal=trial.profile.feature.key, request_id=key)


async def run(store, trial, supervisor, *, key="test", **controls):
    return await drive(store, req(trial, key), trial.profile, trial.read, review, supervisor=supervisor, **controls)


@pytest.mark.anyio
async def test_direct_selection_recovery_record_replay(tmp_path, monkeypatch):
    def forbidden(*args):
        pytest.fail("A direct observation cannot use the table designer")

    monkeypatch.setattr(TableDesigner, "propose", forbidden)
    trial = orders(0, "FAIL")
    store = SQLiteCycles(tmp_path / "runs.db")
    spy = Spy()
    supervisor = Supervisor(trial.task, spy)
    waiting = await run(store, trial, supervisor, ready=False)
    assert waiting.status == "WAITING" and not spy.prompts
    first = await run(store, trial, supervisor, steps=1)
    assert first.actions[0].check == "ui" and len(spy.prompts) == 1
    assert first.session.calls[0].decision.criteria[0].source == "req-2"
    final = await run(SQLiteCycles(tmp_path / "runs.db"), trial, supervisor)
    assert final.snapshot()["verdict"] == "FAIL" and final.session.tokens == 30
    assert [a.check for a in final.actions][:3] == ["ui", "api", "inventory"]
    assert len(spy.prompts) == 2 and json.loads(spy.prompts[-1].data)["observations"] == [
        {"check": "ui", "result": "FAIL"}
    ]
    assert await run(store, trial, supervisor) == final and len(spy.prompts) == 2
    recording = Recording.model_validate_json(canonical(final.session.recording()))
    replay = await run(store, trial, Supervisor(trial.task, Replay(recording)), key="replay")
    assert replay.session.tokens == 0 and replay.snapshot()["verdict"] == "FAIL"
    assert [a.check for a in replay.actions] == [a.check for a in final.actions]
    changed = await run(store, trial, Supervisor("Different task", Replay(recording)), key="different")
    assert changed.reason == "REPLAY_MISMATCH" and not changed.reads
    with pytest.raises(RuntimeFailure) as exc:
        await run(store, trial, replace(supervisor, task="New priority"))
    assert exc.value.code == "REQUEST_CONFLICT"


@pytest.mark.anyio
async def test_two_tasks_select_different_first_checks(tmp_path):
    trial = orders(0, "PASS")
    store = SQLiteCycles(tmp_path / "runs.db")
    for key in ("inventory", "ui", "api"):
        result = await run(store, trial, Supervisor(f"Prioritize {key}", Script()), key=key, steps=1)
        assert result.actions[0].check == key


@pytest.mark.anyio
@pytest.mark.parametrize("expected", ["PASS", "FAIL", "INCONCLUSIVE"])
async def test_table_boundary_expansion(tmp_path, expected):
    trial = access(10, expected)
    run_state = await run(SQLiteCycles(tmp_path / "runs.db"), trial, Supervisor(trial.task, Script()))
    assert run_state.snapshot()["verdict"] == expected
    assert len(run_state.flow.audit.targets) == 3
    assert run_state.session.calls[0].decision.boundaries[0].threshold == 10
    assert [v.value for v in trial.profile.checks[0].expected] == [False, True, True]


@pytest.mark.anyio
async def test_stale_table_is_a_gap_before_any_reads(tmp_path):
    trial = access(10, "PASS", approved=5)
    state = await run(SQLiteCycles(tmp_path / "runs.db"), trial, Supervisor(trial.task, Script()))
    assert state.reason == "BOUNDARY_CONFLICT" and not state.reads
    assert state.snapshot()["verdict"] == "INCONCLUSIVE"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        (lambda a: a | {"operation": "orders.cancel"}, "INVALID_ADVICE"),
        (lambda a: a | {"criteria": []}, "UNGROUNDED_ANALYSIS"),
        (lambda a: a | {"choice": "unapproved"}, "NO_PROGRESS"),
        (lambda a: a | {"mode": "stop", "choice": None}, "NEEDS_DECISION"),
        (lambda a: a | {"mode": "select"}, "INVALID_DESIGN_TOOL"),
    ],
)
async def test_model_cannot_grant_authority(tmp_path, fault, reason):
    trial = orders(0, "PASS")
    state = await run(SQLiteCycles(tmp_path / "runs.db"), trial, Supervisor(trial.task, Spy(fault)))
    assert state.reason == reason and state.reads == 0 and state.session.tokens == 15
    assert state.snapshot()["verdict"] == "INCONCLUSIVE"


@pytest.mark.anyio
async def test_no_progress_after_first_observation(tmp_path):
    trial = orders(0, "PASS")
    spy = Spy(lambda a: a | {"choice": "ui"})
    state = await run(SQLiteCycles(tmp_path / "runs.db"), trial, Supervisor(trial.task, spy))
    assert state.reason == "NO_PROGRESS" and state.reads == 1 and len(spy.prompts) == 2


@pytest.mark.anyio
@pytest.mark.parametrize(("limits", "reads"), [(Limits(max_calls=1), 1), (Limits(max_tokens=10), 0)])
async def test_budget(tmp_path, limits, reads):
    trial = orders(0, "PASS")
    state = await run(SQLiteCycles(tmp_path / "runs.db"), trial, Supervisor(trial.task, Spy(), limits))
    assert state.reason == "MODEL_BUDGET" and state.reads == reads and state.session.tokens == 15
    assert state.snapshot()["verdict"] == "INCONCLUSIVE"


@pytest.mark.anyio
async def test_redaction_and_blinding(tmp_path):
    spy = Spy()
    redactor = SecretRedactor()
    redactor.register("private-value")
    trial = orders(0, "FAIL")
    state = await run(
        SQLiteCycles(tmp_path / "runs.db"), trial, Supervisor("Prioritize UI private-value", spy, redactor=redactor)
    )
    for prompt in spy.prompts:
        assert all(
            value not in prompt.data
            for value in (
                "private-value",
                trial.profile.subject,
                trial.profile.build,
                trial.profile.catalog,
                "expected",
            )
        )
    assert "private-value" not in state.model_dump_json()
    assert "FAIL" not in spy.prompts[0].data


@pytest.mark.anyio
async def test_claim_precedes_model_and_cancel_fences_old_decision(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()

    class Gate(Spy):
        async def complete(self, prompt):
            entered.set()
            await release.wait()
            return await super().complete(prompt)

    trial = orders(0, "PASS")
    store = SQLiteCycles(tmp_path / "runs.db")
    host = Supervisor(trial.task, Gate())
    worker = asyncio.create_task(run(store, trial, host))
    await asyncio.wait_for(entered.wait(), 3)
    claimed = await run(store, trial, host)
    assert claimed.session.pending and claimed.status == "RUNNING" and not claimed.actions
    cancelled = await run(store, trial, host, cancel=True)
    release.set()
    with pytest.raises(RuntimeFailure) as exc:
        await worker
    assert exc.value.code == "STALE_WRITER"
    assert cancelled.status == "CANCELLED" and cancelled.session.tokens is None
    assert await run(store, trial, host) == cancelled


@pytest.mark.anyio
async def test_invalid_or_unmetered_completion(tmp_path):
    class Unknown(Spy):
        async def complete(self, prompt):
            result = await super().complete(prompt)
            return result.model_copy(
                update={"usage": Usage(input_tokens=None, output_tokens=None, meter_complete=False)}
            )

    trial = orders(0, "PASS")
    state = await run(SQLiteCycles(tmp_path / "runs.db"), trial, Supervisor(trial.task, Unknown()))
    assert not state.reads and state.session.tokens is None and state.reason == "MODEL_BUDGET"


@pytest.mark.anyio
async def test_evaluation_denominator_and_cost(tmp_path):
    tasks = suite(68)
    assert len(tasks) == 30
    assert {t.profile.project for t in tasks} == {"credits", "orders"}
    assert all(sum(t.expected == v for t in tasks) == 10 for v in ("PASS", "FAIL", "INCONCLUSIVE"))
    result = await evaluate(
        SQLiteCycles(tmp_path / "runs.db"), Spy(lambda a: a | {"choice": "unbound"}), tasks[:3], repeats=2
    )
    assert len(result["rows"]) == 12
    assert result["summary"]["control"]["correct"] == 3
    assert (
        result["summary"]["candidate"].items()
        >= dict(correct=0, first_attempts=3, false_pass=0, tokens_all_attempts=90, currency_cost=None).items()
    )


@pytest.mark.anyio
async def test_model_lease_expiry_never_resends_after_loss(tmp_path):
    now = "2027-01-01T00:00:00Z"
    store = SQLiteCycles(tmp_path / "runs.db", clock=lambda: now)
    trial = orders(0, "PASS")
    entered = asyncio.Event()

    class Lost(Spy):
        async def complete(self, prompt):
            entered.set()
            await asyncio.Event().wait()

    host = Supervisor(trial.task, Lost(), Limits(timeout=1))
    worker = asyncio.create_task(run(store, trial, host))
    await asyncio.wait_for(entered.wait(), 3)
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    now = "2027-01-01T00:00:02Z"
    state = await run(store, trial, host)
    assert state.terminal and state.reason == "MODEL_TIMEOUT" and not state.reads
    assert state.session.tokens is None and len(state.session.calls) == 1
    assert await run(store, trial, host) == state


@pytest.mark.anyio
async def test_provider_failure_does_not_leak_diagnostics(tmp_path):
    class Broken(Spy):
        async def complete(self, prompt):
            raise OSError("synthetic-private-message")

    trial = orders(0, "PASS")
    state = await run(SQLiteCycles(tmp_path / "runs.db"), trial, Supervisor(trial.task, Broken()))
    assert state.reason == "MODEL_UNAVAILABLE" and "synthetic-private-message" not in state.model_dump_json()


@pytest.mark.anyio
async def test_replay_continues_after_a_process_boundary(tmp_path):
    trial = orders(1, "PASS")
    store = SQLiteCycles(tmp_path / "runs.db")
    original = await run(store, trial, Supervisor(trial.task, Spy()))

    def replay():
        return Supervisor(trial.task, Replay(original.session.recording()))

    await run(store, trial, replay(), key="replay", steps=1)
    done = await run(store, trial, replay(), key="replay")
    assert done.snapshot()["verdict"] == "PASS" and done.session.tokens == 0


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["MODEL_LOGIN_REQUIRED", "MODEL_UNSUPPORTED", "PROVIDER_CHANGED"])
async def test_suite_halts_on_unusable_provider(tmp_path, reason):
    from qa_autonomous.sdk.messages import rejected

    class Expired(Spy):
        async def complete(self, prompt):
            raise rejected(reason)

    result = await evaluate(SQLiteCycles(tmp_path / "runs.db"), Expired(), suite(42)[:3], repeats=2)
    assert result["halted"] == reason
    assert result["summary"]["candidate"]["first_attempts"] == 1
    assert result["summary"]["candidate"]["correct"] == 0
    assert result["rows"][-1]["usage"]["tokens"] is None


@pytest.mark.anyio
async def test_first_attempt_priority_is_independent_of_verdict(tmp_path):
    # The quoted objective is absent in the paraphrase. The script misses it,
    # but mandatory coverage still finds the defect.
    trials = [
        orders(0, "INCONCLUSIVE"),
        replace(orders(1, "FAIL"), task="Start with the backend response."),
        orders(3, "PASS"),
        access(10, "PASS"),
    ]
    spy = Spy()
    result = await evaluate(SQLiteCycles(tmp_path / "runs.db"), spy, trials, repeats=2)
    candidate = result["summary"]["candidate"]
    assert candidate["correct"] == 4
    assert candidate["priority_tasks"] == 2 and candidate["priority_hits"] == 1
    assert result["summary"]["control"]["priority_hits"] == 0
    assert all("expected_first" not in p.data for p in spy.prompts)
    assert [r["first_operation"] for r in result["rows"] if r["arm"] == "candidate" and r["attempt"] == 1][:2] == [
        "browser.observe",
        "orders.list",
    ]


@pytest.mark.anyio
async def test_early_stop_can_find_defect_but_miss_required_coverage(tmp_path):
    def stop_after_design(answer):
        return answer | {"mode": "stop", "choice": None} if answer["mode"] == "select" else answer

    spy = Spy(stop_after_design)
    result = await evaluate(SQLiteCycles(tmp_path / "runs.db"), spy, [orders(2, "FAIL")])
    pending = json.loads(spy.prompts[-1].data)["pending"]
    assert {c["id"] for c in pending if c["mandatory"]} == {"api", "ui"}
    assert spy.prompts[0].instructions != spy.prompts[-1].instructions
    assert result["rows"][-1]["reason"] == "NEEDS_DECISION"
    assert result["rows"][-1]["correct"] and result["rows"][-1]["unattempted"] == 2
    assert result["summary"]["candidate"]["partial_runs"] == 1
    assert result["summary"]["control"]["partial_runs"] == 0
