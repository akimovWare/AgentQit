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
from qa_autonomous.core.plan import Check, Plan
from qa_autonomous.sdk import SubmitPlan
from qa_autonomous.sdk.messages import Fact, PlanCheck, Reply, Step, digest, utc_now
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


@pytest.fixture(params=[Plan, SubmitPlan])
def linked_plan(request):
    data = make_plan(read_brief("demo"), "pass").model_dump(mode="json")
    if request.param is SubmitPlan:
        data = {
            "kind": "submit_plan",
            "criteria": [
                {
                    "criterion_id": "availability",
                    "source_refs": ["almanac"],
                    "expectation": "Only open slots are available.",
                    "mandatory": True,
                    "rule_ref": "slots",
                }
            ],
            "checks": [
                {
                    "check_id": check["check_id"],
                    "criterion_ids": ["availability"],
                    "risk": check["risk"],
                    "technique": check["technique"],
                    "precondition_refs": [],
                    "action_refs": ["preview"],
                    "prerequisites": [],
                    "expected_refs": [check["rule"]],
                    "within_seconds": 30,
                }
                for check in data["checks"]
            ],
        }
    data["checks"][1]["prerequisites"] = ["clear"]
    return request.param, data


def test_only_prerequisites_round_trip(linked_plan):
    model, data = linked_plan
    data["checks"].reverse()
    parsed = model.model_validate_json(json.dumps(data))
    assert parsed.checks[0].prerequisites == ("clear",)
    assert json.loads(parsed.model_dump_json(by_alias=True)) == data
    assert model(**parsed.model_dump()) == parsed


@pytest.mark.parametrize(("check", "plan", "required"), [(Check, Plan, False), (PlanCheck, SubmitPlan, True)])
def test_prerequisite_metadata_matches_the_schema(check, plan, required):
    field = check.model_fields["prerequisites"]
    assert field.is_required() is required
    assert field.alias is field.validation_alias is field.serialization_alias is None
    for mode in ("validation", "serialization"):
        schema = plan.model_json_schema(mode=mode)["$defs"][check.__name__]
        assert schema["additionalProperties"] is False
        assert ("prerequisites" in schema["required"]) is required
        assert schema["properties"]["prerequisites"]["type"] == "array"
        assert set(schema["properties"]) == set(check.model_fields)


@pytest.mark.parametrize("keep_original", [False, True])
def test_unknown_check_field_is_rejected(linked_plan, keep_original):
    model, data = linked_plan
    check = data["checks"][1]
    check["unexpected"] = ["clear"]
    if not keep_original:
        del check["prerequisites"]
    with pytest.raises(ValidationError) as error:
        model.model_validate_json(json.dumps(data))
    assert any(e["type"] == "extra_forbidden" and e["loc"] == ("checks", 1, "unexpected") for e in error.value.errors())


def test_duplicate_json_key_cannot_remove_a_prerequisite(linked_plan):
    model, data = linked_plan
    raw = json.dumps(data).replace('"prerequisites": ["clear"]', '"prerequisites": ["clear"], "prerequisites": []')
    with pytest.raises(ValidationError, match="Duplicate JSON key"):
        model.model_validate_json(raw)
    if model is SubmitPlan:
        reply = asyncio.run(Rehearsal().decide(step())).model_dump(mode="json")
        reply["decision"]["proposal"] = "placeholder"
        with pytest.raises(ValidationError, match="Duplicate JSON key"):
            Reply.model_validate_json(json.dumps(reply).replace('"placeholder"', raw).encode())


@pytest.mark.parametrize(
    ("index", "changes"),
    [
        (0, {"prerequisites": ["service"]}),
        (1, {"prerequisites": ["missing"]}),
        (1, {"prerequisites": ["clear", "clear"]}),
        (1, {"check_id": "clear", "prerequisites": []}),
    ],
    ids=["cycle", "unknown", "duplicate", "repeated_id"],
)
def test_invalid_dependency_graph(linked_plan, index, changes):
    model, data = linked_plan
    data["checks"][index].update(changes)
    with pytest.raises(ValidationError):
        model.model_validate_json(json.dumps(data))


def test_independent_check_default_is_host_only(linked_plan):
    model, data = linked_plan
    del data["checks"][0]["prerequisites"]
    if model is Plan:
        assert model.model_validate_json(json.dumps(data)).checks[0].prerequisites == ()
    else:
        with pytest.raises(ValidationError, match="prerequisites"):
            model.model_validate_json(json.dumps(data))


def test_prerequisites_survive_a_round_trip_and_bind_the_plan():
    demo = make_plan(read_brief("demo"), "pass")
    # Legacy unmarked plans retain their pins. A demo is a distinct approval.
    body = demo.model_dump(mode="json")
    assert body.pop("mode") == "demo"
    original = Plan.model_validate_json(json.dumps(body))
    assert original.mode == "task" and original.ref != demo.ref
    assert original.ref == "plan-a6d5d089483c953761136f9efc5848d848914619b37848437bb320b99fe1dbdd"
    body = original.model_dump(mode="json")
    body["checks"][1]["prerequisites"] = [body["checks"][0]["check_id"]]
    linked = Plan.model_validate_json(json.dumps(body))
    assert linked.checks[1].prerequisites == (linked.checks[0].check_id,)
    assert linked.ref != original.ref
    assert linked.ref == "plan-" + digest(body)
    assert linked.ref == "plan-53ba53e014931a55d59049463c1645dab0269c59fca8e3544a13125120a34cdf"
    assert Plan.model_validate_json(linked.model_dump_json()) == linked
