"""Providers are discovered statically. Every result is untrusted until checked."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from qa_autonomous.adapters.bridge import BridgeModel, LocalProcess
from qa_autonomous.adapters.local import Observatory, Rehearsal, load_profile, make_plan, read_brief
from qa_autonomous.adapters.sqlite import SQLiteStore
from qa_autonomous.core.engine import Runner, new_run
from qa_autonomous.core.plan import Plan
from qa_autonomous.sdk.messages import Fact, Reply, Step, digest, utc_now
from qa_autonomous.sdk.registry import Pin, fingerprint, inspect_provider
from qa_runtime.errors import RuntimeFailure


def step():
    return Step(
        schema="qa.step/v1",
        provider="rehearsal",
        run_id="run",
        attempt_id="first",
        call_id="proposal",
        plan_ref="plan",
        plan_version=1,
        deadline_at="2099-01-01T10:00:00Z",
        goal="Inspect a single slot.",
        checks=("slot",),
        facts=(Fact(ref="rule", kind="requirement", summary="Only open slots are available."),),
        operations=("dome.preview",),
        input_refs=("clear",),
        token_ceiling=1000,
    )


@pytest.mark.parametrize(("field", "value"), [("permission", True), ("url", "https://host.invalid"), ("args", {})])
def test_untrusted_fields(field, value):
    raw = asyncio.run(Rehearsal().decide(step())).model_dump(mode="json", by_alias=True)
    raw["decision"]["proposal"][field] = value
    with pytest.raises(ValidationError):
        Reply.model_validate_json(json.dumps(raw))


@pytest.mark.parametrize(
    ("field", "value"), [("operation", "dome.write"), ("input_refs", ["other"]), ("expected_ref", "fake")]
)
def test_out_of_scope_no_transport(tmp_path, field, value):
    class Foreign(Rehearsal):
        async def decide(self, s):
            raw = (await super().decide(s)).model_dump(mode="json", by_alias=True)
            raw["decision"]["proposal"][field] = value
            return Reply.model_validate_json(json.dumps(raw))

    async def perform():
        store = SQLiteStore(tmp_path / "qa.db")
        p = make_plan(read_brief("demo"), "pass")
        r = await store.create(
            new_run(
                plan=p,
                owner="local",
                request_id="read",
                profile="demo",
                provider="rehearsal",
                provider_hash=digest(load_profile("demo")),
                now=utc_now(),
            )
        )
        host = Observatory(p)
        host.observe = Mock(side_effect=AssertionError)
        done = await Runner(store, host, Foreign(), r.provider_hash).drive(r)
        assert done.status == "BLOCKED" and done.reason == "ACTION_OUT_OF_SCOPE"
        host.observe.assert_not_called()

    asyncio.run(perform())


def test_complete_binding_and_time():
    s = step()
    r = asyncio.run(Rehearsal().decide(s))
    for k in ("run_id", "attempt_id", "call_id", "provider", "plan_ref"):
        with pytest.raises(RuntimeFailure):
            r.model_copy(update={k: "wrong"}).verify(s, utc_now())
    with pytest.raises(RuntimeFailure):
        r.verify(s, s.deadline_at)
    with pytest.raises(ValidationError):
        Step.model_validate_json(s.model_dump_json().replace('"plan_version":1', '"plan_version":true'))


@pytest.mark.parametrize("mode", ["normal", "extra", "wrong"])
def test_bridge_and_python_agree(mode):
    async def perform():
        s = step()
        process = await LocalProcess.start(sys.executable, "-I", str(Path(__file__).with_name("peer.py")), mode)
        bridge = BridgeModel(process)
        try:
            if mode == "normal":
                assert await bridge.decide(s) == await Rehearsal().decide(s)
            else:
                with pytest.raises(RuntimeFailure):
                    await bridge.decide(s)
        finally:
            await bridge.aclose()
        assert process.process.returncode == 0

    asyncio.run(perform())


def test_static_inventory_before_import(tmp_path, monkeypatch):
    file = Path("qa_autonomous_providers/verified.json")
    (tmp_path / file).parent.mkdir()
    manifest = {"provider": "verified", "role": "model", "version": "1.0.0", "transport": "python"}
    (tmp_path / file).write_text(json.dumps({**manifest, "schema": "qa.provider/v1", "capabilities": ["decide"]}))
    code = tmp_path / "observer.py"
    code.write_text("raise AssertionError()")
    dist = SimpleNamespace(
        name="demo", version="1.0.0", files=[file, Path("observer.py")], locate_file=lambda name: tmp_path / name
    )
    point = SimpleNamespace(dist=dist, value="observer:create", load=Mock(side_effect=AssertionError))
    pin = Pin(**manifest, distribution="demo", entry=point.value, sha256=fingerprint(dist))
    points = []
    monkeypatch.setattr("qa_autonomous.sdk.registry.metadata.entry_points", lambda **kwargs: points)
    with pytest.raises(RuntimeFailure, match="one installed model"):
        inspect_provider(pin)
    points.extend([point, point])
    with pytest.raises(RuntimeFailure):
        inspect_provider(pin)
    points.pop()
    with pytest.raises(RuntimeFailure):
        inspect_provider(pin.model_copy(update={"version": "2.0.0"}))
    verified = inspect_provider(pin)
    code.write_text("pass")
    with pytest.raises(RuntimeFailure):
        verified.create(None)
    point.load.assert_not_called()


def test_invalid_dependency_graph():
    plan = make_plan(read_brief("demo"), "pass")
    for dep in ("service", "missing"):
        data = plan.model_dump(mode="json")
        data["checks"][0]["prerequisites"] = [dep]
        data["checks"][1]["prerequisites"] = ["clear"]
        with pytest.raises(ValidationError):
            Plan.model_validate_json(json.dumps(data))


def test_prerequisites_survive_a_round_trip_and_bind_the_plan():
    original = make_plan(read_brief("demo"), "pass")
    body = original.model_dump(mode="json")
    body["checks"][1]["prerequisites"] = [body["checks"][0]["check_id"]]
    linked = Plan.model_validate_json(json.dumps(body))
    assert linked.checks[1].prerequisites == (linked.checks[0].check_id,)
    assert linked.ref != original.ref
    assert Plan.model_validate_json(linked.model_dump_json()) == linked
