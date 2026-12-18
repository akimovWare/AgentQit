from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager

import pytest

from tools.orders_lab import trials
from tools.orders_lab.models import Endpoint
from tools.orders_lab.scheduler import GuardedClient, Leases, Meter, Stopped, TeamTrace
from tools.orders_lab.scoring import MissingEvidence
from tools.orders_lab.teams import ARMS, REGIMES, Batch, Settings

pytestmark = pytest.mark.anyio


async def test_same_cases_and_independent_repetitions_do_not_inflate_recall():
    settings = Settings(seed=9, calls=250, tools=132)
    baseline = None
    for regime in REGIMES:
        for arm in ARMS:
            batch = Batch(arm, regime, settings, tasks=("target", "replay"))
            baseline = baseline or batch.cases
            assert batch.cases == baseline
            report = await batch.run()
            assert report["verified_findings"] == 2 and report["verified_cases"] == 4
            assert report["coverage"] == report["recall"] == 1
            assert report["target_reached"] and report["target_seconds"] > 0
            assert report["false_alarms"] == report["coordination_cost"] == report["incomplete_attempts"] == 0
            assert report["coordination_calls"] == int(arm == "coordinated")
            assert report["duplicate_work"] == (8 if arm == "independent" else 0)
            assert report["queue_seconds"] >= 0 and report["verification_calls"] == 2 * report["attempts"]
            sessions = {a.outcome.trace.session for a in batch.attempts}
            assert len(sessions) == report["attempts"] and None not in sessions
            assert all(sid not in json.dumps(report) for sid in sessions)


async def test_writer_and_slot_contention_expiration_and_cancellation():
    pool = Leases(2)
    ready = asyncio.Event()
    acquired = asyncio.Event()

    async def occupy():
        async with pool.hold("A", 10):
            ready.set()
            await asyncio.Future()

    async def writer():
        async with pool.hold("A", 1):
            acquired.set()

    first = asyncio.create_task(occupy())
    await ready.wait()
    contender = asyncio.create_task(writer())
    async with pool.hold("B", 1):
        await asyncio.sleep(0)
        assert not acquired.is_set()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01), pool.hold("C", 1):
                pytest.fail("exceeded the global concurrency limit")
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.wait_for(contender, 1)
    assert acquired.is_set()
    with pytest.raises(TimeoutError):
        async with pool.hold("A", 0.01):
            await asyncio.Future()
    async with pool.hold("A", 1), pool.hold("B", 1):
        pass


@pytest.mark.parametrize(("calls", "tools", "reason"), [(11, 100, "calls"), (150, 9, "tools"), (1, 1, "calls")])
async def test_aggregate_budget_still_pays_for_cleanup(calls, tools, reason):
    batch = Batch("static", "budget", Settings(calls=calls, tools=tools), tasks=("replay", "target"))
    report = await batch.run()
    assert report["calls"] <= calls and report["tools"] <= tools
    assert report["stopped"] == reason
    assert not report["target_reached"] and report["target_seconds"] is None
    for attempt in batch.attempts:
        trace = attempt.outcome.trace
        if trace.session:
            assert trace.events[-1].name == "close_session" and trace.events[-1].status == "ok"


async def test_verification_itself_requires_credit():
    # One replay needs nine tools including close, seven decisions, and one judge.
    batch = Batch("single", "budget", Settings(calls=16), tasks=("replay",))
    report = await batch.run()
    assert report["calls"] == 16 and report["verification_calls"] == 1
    assert report["verified_cases"] == 0 and report["stopped"] == "calls"


async def test_invalid_coordinator_proposal_charged_and_retried_without_exposing_labels(monkeypatch):
    requests = []

    async def bridge(self, payload):
        requests.append(payload)
        assert payload["role"] == "coordinator"
        assert payload["tasks"][0] == payload["tasks"][1]
        assert payload["token_limit"] == (12 if payload["attempt"] == 0 else 6)
        return {"queues": [[0], [payload["attempt"]], []], "tokens": 6, "cost": 0.5}

    monkeypatch.setattr(Endpoint, "request", bridge)
    planner = Endpoint("http://127.0.0.1:8765", "local")
    report = await Batch("coordinated", "budget", Settings(tokens=12), coordinator=planner, tasks=("target",)).run()
    assert report["coordination_calls"] == len(requests) == 2
    assert report["coordination_tokens"] == report["charged_tokens"] == 12
    assert report["coordination_cost"] == report["cost"] == report["retries"] == 1
    assert report["verified_cases"] == 2


async def test_invalid_allocation_cannot_trigger_execution(monkeypatch):
    async def bridge(self, payload):
        return {"queues": [[False], [1], []]}

    monkeypatch.setattr(Endpoint, "request", bridge)
    planner = Endpoint("http://127.0.0.1", "v1")
    report = await Batch("coordinated", "budget", coordinator=planner, tasks=("target",)).run()
    assert report["stopped"] == "coordination_error" and report["attempts"] == 0
    assert report["retries"] == 1 and report["cost"] is None


@pytest.mark.parametrize("usage", [None, 5, 6])
async def test_total_token_limit_includes_unknowns_and_rejects_overrun(monkeypatch, usage):
    requests = []

    async def bridge(self, payload):
        requests.append(payload)
        assert payload["role"].startswith("worker-") and payload["token_limit"] == 5
        return {"action": "discover", "tokens": usage}

    monkeypatch.setattr(Endpoint, "request", bridge)
    worker = Endpoint("http://127.0.0.1", "v1")
    result = await Batch("static", "budget", Settings(tokens=5), worker=worker, tasks=("replay",)).run()
    assert result["stopped"] == ("bridge_overrun" if usage == 6 else "tokens")
    assert result["charged_tokens"] == (usage or 5) and result["tokens"] == usage
    assert len(requests) == 1 and not result["target_reached"]


async def test_concurrent_token_reservations_and_refunds():
    meter = Meter(None, 10, 10, 8, 6)
    trace = TeamTrace("x", "ui", "worker", "v1", 17, 1, meter=meter, remote=True)
    with trace.record("model", "choose") as a, trace.record("model", "choose") as b:
        assert (a.token_limit, b.token_limit) == (6, 2)
        a.tokens, b.tokens = 2, 1
    assert meter.tokens == 5 and meter.charged_tokens == 3
    with trace.record("model", "choose") as c:
        assert c.token_limit == 5
    with pytest.raises(Stopped), trace.record("model", "choose"):
        pytest.fail("unknown token use must retain the entire reservation")


async def test_deadline_preempts_workers_and_preserves_unmet_target():
    class Slow:
        revision = "slow"

        async def run(self, trace, act):
            await asyncio.Future()

    batch = Batch("static", "deadline", Settings(seconds=1), worker=Slow(), tasks=("replay",))
    report = await asyncio.wait_for(batch.run(), 10)
    assert report["expired"] == 2 and report["stopped"] == "deadline"
    assert not report["target_reached"] and report["target_seconds"] is None
    for attempt in batch.attempts:
        trace = attempt.outcome.trace
        if trace.session:
            assert trace.events[-1].name == "close_session"
        async with batch.leases.hold(attempt.index, 1):
            pass


@pytest.mark.parametrize("loss", ["exception", "unknown"])
async def test_lost_write_response_reads_back_real_orders_without_retry(monkeypatch, loss):
    original = trials.fixture
    writes = []

    @asynccontextmanager
    async def dropped(*args):
        async with original(*args) as (client, origin):

            class Drop:
                async def call_tool(self, name, arguments, **options):
                    response = await client.call_tool(name, arguments, **options)
                    if name == "invoke_operation":
                        writes.append(arguments["session_id"])
                        if loss == "exception":
                            raise TimeoutError
                        return response.model_copy(
                            update={"is_error": True, "structured_content": {"error": {"execution_outcome": "unknown"}}}
                        )
                    return response

            yield Drop(), origin

    monkeypatch.setattr(trials, "fixture", dropped)
    batch = Batch("single", "budget", tasks=("replay",))
    report = await batch.run()
    assert len(set(writes)) == len(writes) == report["observed_after_loss"] == 2
    assert report["verified_cases"] == report["unresolved_writes"] == 0
    for attempt in batch.attempts:
        trace = attempt.outcome.trace
        assert sum(e.name == "observe_operation" for e in trace.events) == 1
        with pytest.raises(MissingEvidence):
            await GuardedClient(None, trace).call_tool("invoke_operation", {})


@pytest.mark.browser
@pytest.mark.skipif(os.environ.get("AGENTQIT_BROWSER_TESTS") != "1", reason="requires Chromium")
async def test_concurrent_ui_executors_use_separate_sessions():
    batch = Batch("static", "deadline", tasks=("ui",))
    report = await batch.run()
    assert report["verified_cases"] == 2 and report["verified_findings"] == 1
    left, right = (a.outcome.trace for a in batch.attempts)
    assert left.session != right.session
    assert max(left.started, right.started) < min(a.outcome.finished for a in batch.attempts)


async def test_fabricated_findings_remain_false_alarms_or_incomplete(monkeypatch):
    async def bridge(self, payload):
        return {"verdict": "FAIL", "refs": ["made-up"], "tokens": 1}

    monkeypatch.setattr(Endpoint, "request", bridge)
    worker = Endpoint("http://127.0.0.1", "pinned")
    result = await Batch("independent", "deadline", worker=worker, tasks=("target",)).run()
    assert result["false_alarms"] == 3
    assert result["incomplete_attempts"] == 6
    assert result["verified_findings"] == result["coverage"] == result["recall"] == 0
    assert not result["target_reached"] and result["target_seconds"] is None


async def test_workers_wait_for_reserved_tokens_before_declaring_exhaustion(monkeypatch):
    async def bridge(self, payload):
        await asyncio.sleep(0.025)
        history = payload["history"]
        if len(history) == 3:
            verdict = "PASS" if len(history[-1]["value"]["orders"]) == 1 else "FAIL"
            return {"verdict": verdict, "refs": [h["ref"] for h in history], "tokens": 1}
        return {"action": ("create", "replay", "list")[len(history)], "tokens": 1}

    monkeypatch.setattr(Endpoint, "request", bridge)
    settings = Settings(tokens=20, per_request=20, parallel=2)
    worker = Endpoint("http://127.0.0.1", "v1")
    batch = Batch("static", "budget", settings, worker=worker, tasks=("replay",))
    report = await batch.run()
    assert report["stopped"] is None and report["verified_cases"] == 2
    assert report["tokens"] == report["charged_tokens"] == 8
    assert batch.meter.tokens == 12 and batch.meter.pending == 0


async def test_batch_cannot_reuse_evidence_or_timestamps():
    batch = Batch("single", "budget", tasks=("replay",))
    result = await batch.run()
    with pytest.raises(RuntimeError, match="single-use"):
        await batch.run()
    assert result == batch.report()
    assert result["attempts"] == 2 and result["target_seconds"] >= 0


async def test_timeout_during_teardown_preserves_false_alarm_without_credit(monkeypatch):
    original = trials.fixture

    @asynccontextmanager
    async def delayed(*args):
        async with original(*args) as pair:
            yield pair
            await asyncio.Future()

    async def bridge(self, payload):
        return {"verdict": "FAIL", "refs": ["made-up"], "tokens": 1}

    monkeypatch.setattr(Endpoint, "request", bridge)
    monkeypatch.setattr(trials, "fixture", delayed)
    worker = Endpoint("http://127.0.0.1", "v1")
    batch = Batch("static", "deadline", Settings(seconds=2), worker=worker, tasks=("replay",))
    report = await asyncio.wait_for(batch.run(), 10)
    assert report["expired"] == 2 and report["false_alarms"] == 1
    assert report["verified_cases"] == report["verified_findings"] == 0
