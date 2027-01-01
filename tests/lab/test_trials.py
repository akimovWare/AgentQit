from __future__ import annotations

import json
import os
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, TextContent

from tools.orders_lab.events import JOURNALED, Trace, TracedClient
from tools.orders_lab.models import Endpoint, Scripted
from tools.orders_lab.trials import Outcome, aggregate, check_baseline, experiment, run_trial


def trace(task="replay"):
    return Trace("batch", task, "candidate", Scripted.revision, 17, 90)


@pytest.mark.anyio
@pytest.mark.parametrize(("task", "count"), [("target", 5), ("replay", 3)])
@pytest.mark.parametrize("defective", [True, False])
async def test_real_pairs_and_complete_client_events(task, count, defective):
    log = trace(task)
    outcome = await run_trial(log, defective, Scripted())
    assert outcome.result == ("verified_FAIL" if defective else "verified_PASS")
    assert log.reconciled == count
    assert log.session and log.revision == "scripted/v1" and log.prompt and log.harness
    assert log.seed == 17 and log.deadline_seconds == 90
    tools = [e for e in log.events if e.kind == "tool"]
    assert [e.name for e in tools[:4]] == ["open_session", "search_operations", "plan_operation", "search_operations"]
    assert tools[3].status == "rejected" and tools[3].run_id is None
    assert [e.name for e in tools[-2:]] == ["read_evidence", "close_session"]
    assert len({e.run_id for e in tools if e.name in JOURNALED}) == count
    assert all(e.session == log.session and e.duration >= 0 and e.start >= 0 for e in log.events)
    assert len(set(e.call_id for e in log.events)) == len(log.events)
    summary = aggregate([outcome], log.started)
    assert summary["tool_calls"] == count + 6 and summary["model_calls"] == count + 4
    assert summary["tokens"] == summary["cost"] == summary["retries"] == 0
    assert log.session not in json.dumps(summary)


@pytest.mark.anyio
@pytest.mark.parametrize("structured", [True, False])
async def test_mcp_dual_representation_and_failed_reconciliation(structured):
    log = trace()
    log.session = "s"
    value = {"schema_version": "1.0", "run_id": "r"}
    response = CallToolResult(
        content=[TextContent(type="text", text=json.dumps(value))],
        structured_content=value if structured else None,
    )
    client = AsyncMock()
    client.call_tool.return_value = response
    result = await TracedClient(client, log).call_tool("observe_operation", {})
    assert result.structured_content == value
    assert len(log.events) == 1
    page = {"session_id": "s", "total": 1, "attempts": [{"result": value}]}
    assert log.reconcile(page)
    assert not log.reconcile(page | {"session_id": "another"})
    assert not log.reconcile(page | {"attempts": [{"result": {"run_id": "other"}}]})
    await TracedClient(client, log).call_tool("observe_operation", {})
    assert not log.reconcile(page | {"total": 2, "attempts": page["attempts"] * 2})
    assert log.reconciled is None


@pytest.mark.anyio
async def test_lost_response_is_a_single_interrupted_event():
    log = trace()
    log.session = "s"
    client = AsyncMock()
    client.call_tool.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await TracedClient(client, log).call_tool("invoke_operation", {})
    assert [e.status for e in log.events] == ["interrupted"]
    assert not log.reconcile({"session_id": "s", "total": 0, "attempts": []})


def test_metrics_distinguish_claims_proofs_costs_and_unknowns():
    empty = aggregate([], 0)
    assert all(empty[k] is None for k in ("precision", "recall", "first_verified_seconds", "cost_per_finding"))
    log = trace()
    with log.record("model", "choose") as event:
        event.cost = 2
    batch = [
        Outcome(log, False, "FAIL", "unsupported", 6),
        Outcome(trace(), True, None, "missing_evidence", 7),
        Outcome(trace(), True, "FAIL", "verified_FAIL", 8),
        Outcome(trace(), False, None, "infrastructure_error", 9),
    ]
    metrics = aggregate(batch, 5)
    assert metrics["precision"] == metrics["recall"] == 0.5
    assert metrics["first_verified_seconds"] == 3 and metrics["cost_per_finding"] == 2
    assert metrics["tokens"] is None and metrics["retries"] == 0
    assert metrics["false_alarms"] == metrics["unsupported"] == metrics["infrastructure_errors"] == 1
    assert metrics["inconclusive"] == 2
    event.cost = None
    assert aggregate(batch, 5)["cost_per_finding"] is None


@pytest.mark.anyio
async def test_loopback_bridge_can_only_see_public_tasks_history_and_role(monkeypatch):
    async def reply(self, payload):
        assert set(payload) == {"task", "choices", "history", "seed", "prompt", "role"}
        history = payload["history"]
        assert "invalid" not in payload["choices"]
        if len(history) == 3:
            return {"verdict": "PASS", "refs": [item["ref"] for item in history]}
        return {"action": ("create", "replay", "list")[len(history)], "tokens": 5, "cost": 0.02}

    monkeypatch.setattr(Endpoint, "request", reply)
    bridge = Endpoint("http://127.0.0.1:8765/model", "pinned")
    report = await experiment(bridge, 7, 90, tasks=["replay"])
    assert report["verified_passes"] == report["unsupported"] == 1
    assert report["tokens"] is report["cost"] is None and report["model_calls"] == 8
    assert "pinned" not in json.dumps(report) and bridge.url not in json.dumps(report)


@pytest.mark.parametrize("url", ["http://example.invalid", "http://127.0.0.1/?q=x", "http://a@127.0.0.1"])
def test_bridge_is_local_and_credential_free(url):
    with pytest.raises(ValueError):
        Endpoint(url, "v1")


@pytest.mark.browser
@pytest.mark.skipif(os.environ.get("AGENTQIT_BROWSER_TESTS") != "1", reason="requires Chromium")
@pytest.mark.anyio
async def test_whole_blind_batch():
    summary = await experiment(Scripted(), 17, 90)
    check_baseline(summary, 17, 90)
    assert summary["trials"] == summary["rejected_calls"] == 6
    assert summary["precision"] == summary["recall"] == 1
    assert summary["verified_passes"] == summary["verified_findings"] == 3
    assert summary["inconclusive"] == summary["false_alarms"] == summary["unsupported"] == 0

    with pytest.raises(ValueError, match="cost"):
        check_baseline(summary | {"cost": None}, 17, 90)


def test_baseline_rejects_missing_results_or_different_experiment():
    with pytest.raises(ValueError, match="configuration"):
        check_baseline({}, 18, 90)
    with pytest.raises(ValueError, match="verified_passes"):
        check_baseline({}, 17, 90)
