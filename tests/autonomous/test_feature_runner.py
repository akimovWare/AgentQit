"""Check preparation, dispatch fencing and business verdicts in isolation."""

import asyncio
from pathlib import Path

import pytest

from qa_autonomous.feature.catalog import Inventory
from qa_autonomous.feature.design import TableDesigner, design
from qa_autonomous.feature.fixtures import Intent, Lease, Permit, Receipt, State, Transition, prepare, route
from qa_autonomous.feature.runner import Executor, Observation
from qa_autonomous.sdk.design import Binding, Feature, Value
from qa_autonomous.sdk.messages import digest, rejected
from qa_runtime.errors import RuntimeFailure

EXAMPLE = Path(__file__).parents[2] / "examples/autonomous/pass-check.json"
FUTURE = "2099-01-01T00:00:00Z"
STEPS = (
    Transition(capability="credit", delta=(Value(name="credits", value=1),), max_units=500),
    Transition(capability="buy", delta=(Value(name="passes", value=1), Value(name="credits", value=-20)), max_units=1),
)
CATALOG = Inventory(
    tuple(
        Binding(capability=n, operation=f"visitor.{n}", definition_sha256=digest(n))
        for n in ("credit", "buy", "availability")
    ),
    (),
    (),
)


def state(balance=0, passes=0):
    return State.of({"credits": balance, "passes": passes})


def test_generate_minimal_purchase_chain_without_overfunding():
    path = route(state(3), state(5, 1), STEPS)
    assert [(m.capability, m.units) for m in path] == [("credit", 22), ("buy", 1)]
    assert route(state(5, 1), state(5, 1), STEPS) == ()
    assert route(state(), state(5, 1), STEPS, max_steps=1) is None
    assert route(state(), State.of({"unknown": 1}), STEPS) is None
    assert route(state(7, 1), state(3, 0), STEPS) is None


class Garden:
    def __init__(self):
        self.counter = self.sends = 0
        self.mode = ""
        self.prepared = set()
        self.quarantined = []
        self.visitor = state()

    async def ready(self, feature):
        return "g18" if self.mode == "drift" and self.counter else "g17"

    async def acquire(self, run, case, target):
        self.visitor = state()
        return Lease(run=run, case=case, subject=case, generation=1, expires=FUTURE)

    async def release(self, lease, *, quarantine):
        if quarantine:
            self.quarantined.append(lease.subject)

    async def current(self, lease):
        return self.visitor

    async def authorize(self, intent):
        return Permit(
            actor="operator",
            environment="qa",
            intent=intent.key,
            parameters=digest([intent.key, "args"]),
            expires=FUTURE,
            active=True,
            host_permitted=True,
            allow_mutation=True,
        )

    async def reserve(self, intent, permit):
        if intent.key in self.prepared:
            return False
        self.prepared.add(intent.key)
        return True

    async def dispatch(self, intent, permit):
        self.sends += 1
        self.visitor = intent.move.after
        if self.mode == "cancel":
            raise asyncio.CancelledError
        if self.mode in {"timeout", "unknown"}:
            raise TimeoutError

    async def reconcile(self, intent, permit):
        return Receipt(
            intent=intent.key,
            parameters=permit.parameters,
            reference=f"entry-{self.sends}",
            observed=self.visitor,
            confirmed=self.mode != "unknown",
            evidence=digest(["event", intent.key]),
        )

    async def settle(self, intent, receipt):
        assert self.visitor == receipt.observed

    def oracle(self, objective, vector):
        facts = {v.name: v.value for v in vector.values}
        return facts["credits"] >= 3 and facts["passes"] == 1

    async def read(self, lease, objective, vector):
        self.counter += 1
        if self.mode == "denied":
            raise rejected("ACCESS_DENIED")
        facts = self.visitor.as_dict()
        value = facts["passes"] == 1 and facts["credits"] > 2
        if self.mode in {"broken", "repeat"} or (self.mode == "conflict" and self.counter % 2):
            value = not value
        return Observation(
            attempt=f"attempt-{self.counter}",
            subject=lease.subject,
            build="g17",
            operation="visitor.availability",
            definition=digest("availability"),
            value=value,
            vector=vector.key,
            evidence=digest(0 if self.mode == "repeat" else self.counter),
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "verdict", "reads"),
    [
        ("", "PASS", 6),
        ("timeout", "PASS", 6),
        ("broken", "FAIL", 12),
        ("unknown", "INCONCLUSIVE", 0),
        ("conflict", "INCONCLUSIVE", 12),
        ("repeat", "INCONCLUSIVE", 12),
        ("drift", "INCONCLUSIVE", 1),
        ("denied", "INCONCLUSIVE", 1),
    ],
)
async def test_verdict(mode, verdict, reads):
    feature = Feature.model_validate_json(EXAMPLE.read_bytes())
    plan = await design(feature, TableDesigner())
    host = Garden()
    host.mode = mode
    run = await Executor(host, CATALOG, "operator", STEPS).run("trial", feature, plan)
    assert run.verdict == verdict and host.counter == reads
    if mode == "unknown":
        assert host.sends == 1 and len(host.quarantined) == 1
        assert run.outcomes[0].reason == "WRITE_UNRESOLVED"
    if verdict == "PASS":
        assert host.sends == 9
        assert all(r.reason == "OBSERVED" for r in run.outcomes)
    if verdict == "FAIL":
        assert all(len(r.readings) == 2 for r in run.outcomes)


def intent():
    return Intent(
        lease=Lease(subject="visitor", run="job", case="one", generation=3, expires=FUTURE),
        plan=digest("design"),
        operation="visitor.credit",
        definition=digest("credit"),
        move=route(state(), state(1), STEPS)[0],
        sequence=1,
    )


@pytest.mark.anyio
async def test_cancel_after_commit_reconciles_without_resending():
    host = Garden()
    host.mode = "cancel"
    action = intent()
    with pytest.raises(asyncio.CancelledError):
        await prepare(host, "operator", action)
    receipt = await prepare(host, "operator", action)
    assert receipt.confirmed and host.sends == 1
    assert receipt.observed == state(1)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    [
        {"host_permitted": False},
        {"allow_mutation": False},
        {"active": False},
        {"actor": "designer"},
        {"intent": digest("other")},
        {"expires": "2020-01-01T00:00:00Z"},
    ],
)
async def test_revocation_before_write(change):
    class Revoked(Garden):
        async def authorize(self, action):
            return (await super().authorize(action)).model_copy(update=change)

    host = Revoked()
    with pytest.raises(RuntimeFailure):
        await prepare(host, "operator", intent())
    assert host.sends == 0 and not host.prepared
