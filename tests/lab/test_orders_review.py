"""The caller owns the verdict. The Orders session supplies only the API facts."""

import json
from dataclasses import FrozenInstanceError, replace
from importlib.metadata import EntryPoint

import pytest

from examples.orders.src.qa_product_orders import review
from examples.orders.src.qa_product_orders.reassessment import Check, Fact, Scope
from qa_runtime.api import Session


def test_reopening_preserves_the_original_decision_and_requires_two_fresh_reads():
    scope = Scope("display", "v1", "lamp")
    initial = Check(scope, "off").observe(Fact(scope, 1, "first", "off"))
    opened = initial.observe(Fact(scope, 2, "conflict", "on"))
    once = opened.observe(Fact(scope, 3, "new", "on"))
    failed = once.observe(Fact(scope, 4, "again", "on"))

    assert [step.verdict for step in failed.history] == ["PASS", "INCONCLUSIVE", "INCONCLUSIVE", "FAIL"]
    assert initial.verdict == "PASS" and initial.history == failed.history[:1]
    assert opened.history == failed.history[:2] and once.history == failed.history[:3]
    assert "first" in opened.history[-1].reason and "new" in failed.history[-1].reason
    with pytest.raises(FrozenInstanceError):
        initial.history[0].fact.value = "on"


@pytest.mark.parametrize(
    "change",
    [
        {"scope": replace(review.UI, source="API")},
        {"scope": replace(review.UI, build="other")},
        {"scope": replace(review.UI, entity="other")},
        {"ref": "first"},
        {"ref": "repeat"},
        {"sequence": 3},
        {"sequence": 1},
        {"ref": ""},
        {"value": " "},
    ],
)
def test_unrelated_duplicate_or_stale_fact_cannot_settle_or_advance_a_check(change):
    ui = Check(review.UI, "CANCELLED")
    for number, (ref, value) in enumerate([("first", "CANCELLED"), ("late", "CREATED"), ("repeat", "CREATED")], 1):
        ui = ui.observe(Fact(review.UI, number, ref, value))
    fresh = Fact(review.UI, 4, "confirm", "CREATED")
    assert ui.observe(replace(fresh, **change)) is ui
    assert ui.verdict == "INCONCLUSIVE" and ui.observe(fresh).verdict == "FAIL"


def test_disagreement_restarts_confirmation_and_two_correct_reads_restore_pass():
    ui = Check(review.UI, "CANCELLED")
    for number, value in enumerate(["CANCELLED", "CREATED", "CREATED", "CANCELLED", "CANCELLED"], 1):
        ui = ui.observe(Fact(review.UI, number, str(number), value))
    assert [step.verdict for step in ui.history] == ["PASS", "INCONCLUSIVE", "INCONCLUSIVE", "INCONCLUSIVE", "PASS"]


@pytest.fixture
def orders(monkeypatch):
    # The standard source suite does not install the separately packaged example.
    point = EntryPoint("orders", "examples.orders.src.qa_product_orders:product_plugin", "qa_runtime.products")
    monkeypatch.setattr(
        "qa_runtime.plugins.entry_points", lambda **options: [point] if point.matches(**options) else []
    )


@pytest.mark.anyio
async def test_replaying_a_review_never_repeats_the_write_or_changes_api_evidence(orders, monkeypatch):
    sent = []
    send = review.InMemoryOrders.send

    async def track(self, request, context):
        sent.append(request.method)
        return await send(self, request, context)

    monkeypatch.setattr(review.InMemoryOrders, "send", track)
    action, read = await review.cancel_and_read()
    report = review.review(action, read)
    assert action == Fact(review.API, 1, "orders.cancel", "CANCELLED")
    assert read == Fact(review.API, 2, "orders.get", "CANCELLED")
    assert json.dumps(report) == json.dumps(review.review(action, read))
    assert sent == ["POST", "GET"]
    assert [(row["resolved"], row["passed"], row["verdict"]) for row in report["stages"]] == [
        (2, 2, "PASS"),
        (1, 1, "INCONCLUSIVE"),
        (2, 1, "FAIL"),
    ]
    assert [(row["ref"], row["api"], row["ui"]) for row in report["stages"]] == [
        ("UI-1", "PASS", "PASS"),
        ("UI-2", "PASS", "INCONCLUSIVE"),
        ("UI-4", "PASS", "FAIL"),
    ]
    assert [step["fact"]["ref"] for step in report["journal"]] == ["orders.get", "UI-1", "UI-2", "UI-3", "UI-4"]
    text = review.render(report)
    assert "synthetic" in text and "Session.evidence" in text and "UI-3" in text
    assert report == review.review(*await review.cancel_and_read())


@pytest.mark.anyio
async def test_confirmed_ui_failure_outweighs_an_inconclusive_get(orders, monkeypatch):
    snapshot = review.OrderState.snapshot

    def stale_read(self, order_id):
        return {**snapshot(self, order_id), "status": "CREATED"}

    monkeypatch.setattr(review.OrderState, "snapshot", stale_read)
    report = review.review(*await review.cancel_and_read())
    final = report["stages"][-1]
    assert (final["api"], final["ui"], final["verdict"]) == ("INCONCLUSIVE", "FAIL", "FAIL")
    assert (final["resolved"], final["passed"]) == (1, 0)


def test_review_requires_a_later_get_for_the_same_order_and_build():
    action = Fact(review.API, 1, "orders.cancel", "CANCELLED")
    read = Fact(review.API, 2, "orders.get", "CANCELLED")
    other = replace(review.API, entity="another-order")
    for receipt, observation in (
        (action, action),
        (replace(action, ref="orders.get"), read),
        (action, replace(read, ref="orders.cancel")),
        (action, replace(read, sequence=1)),
        (action, replace(read, scope=review.UI)),
        (action, replace(read, scope=replace(review.API, build="other"))),
        (action, replace(read, scope=other)),
        (replace(action, scope=other), read),
        (replace(action, scope=other), replace(read, scope=other)),
    ):
        with pytest.raises(ValueError, match=r"orders\.get"):
            review.review(receipt, observation)


@pytest.mark.anyio
@pytest.mark.parametrize("damage", ["session", "attempt", "operation", "input", "pending", "body"])
async def test_missing_or_unrelated_record_cannot_be_replaced_by_a_successful_receipt(orders, monkeypatch, damage):
    evidence = Session.evidence

    async def corrupt(self, **kwargs):
        page = await evidence(self, **kwargs)
        read = next(item for item in page.result["attempts"] if item["operation_id"] == "orders.get")
        if damage == "session":
            page.result["session_id"] = "other"
        elif damage == "attempt":
            read["attempt_id"] = "other"
        elif damage == "operation":
            read["operation_id"] = "orders.cancel"
        elif damage == "input":
            read["input"]["order-id"] = "other"
        elif damage == "pending":
            read["result"] = None
        else:
            read["result"]["result"]["body"]["status"] = "CREATED"
        return page

    monkeypatch.setattr(Session, "evidence", corrupt)
    with pytest.raises(RuntimeError, match=r"two attempts|Unmatched evidence"):
        await review.cancel_and_read()


@pytest.mark.parametrize(
    "scope",
    [replace(review.UI, entity="another-order"), replace(review.UI, build="earlier-build"), review.API],
    ids=["wrong-id", "stale-build", "missing-ui"],
)
def test_first_matching_value_requires_current_ui_for_the_same_order(scope):
    pending = Check(review.UI, "CANCELLED")
    observation = Fact(scope, 1, "read", "CANCELLED")
    checked = pending.observe(observation)
    assert checked.verdict == "INCONCLUSIVE" and not checked.history
    assert checked.observe(replace(observation, scope=review.UI)).verdict == "PASS"
