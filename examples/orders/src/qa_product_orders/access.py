"""Host bindings and minimal observations for one authorized Orders subject."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from qa_runtime.access import OperationGrant, WorkspaceAccess, denied
from qa_runtime.contracts import CommandResult, ExitCode, ResultStatus
from qa_runtime.errors import RuntimeFailure

from . import product_knowledge


@dataclass(frozen=True)
class OrderFact:
    order_id: str
    status: str
    attempt_id: str


def _id(value: str) -> str:
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError("Expected a canonical order UUID")
    return value


def _order(body: dict, expected: str, states: tuple[str, ...]) -> dict:
    if _id(body["id"]) != expected or body["status"] not in states:
        raise ValueError("Unrelated or invalid order")
    return {"id": expected, "status": body["status"]}


def _body(response: dict) -> dict:
    if response["status_code"] != 200 or not isinstance(response["body"], dict):
        raise ValueError("Expected an Orders response")
    return response["body"]


def read_fact(result: CommandResult, order_id: str) -> OrderFact:
    """Consume a completed scoped read. A receipt or pending journal entry cannot substitute for it."""
    try:
        if (
            result.command != "invoke orders.get"
            or result.status != ResultStatus.SUCCESS
            or result.exit_code != 0
            or result.error is not None
            or len(result.evidence) != 1
            or not re.fullmatch(r"attempt_[0-9a-f]{32}", result.evidence[0])
        ):
            raise ValueError
        states = next(e.states for e in product_knowledge().entities if e.id == "order")
        order = _order(result.result, order_id, states)
        return OrderFact(order_id, order["status"], result.evidence[0])
    except (ValueError, TypeError, KeyError, StopIteration):
        raise RuntimeFailure(ExitCode.INVALID_INPUT, "INVALID_ORDER_FACT", "Expected a recorded order read.") from None


def orders_access(
    project: str, role: Literal["support", "qa"], order_id: str, *, build: str, ui_url: str | None = None
) -> WorkspaceAccess:
    """Construct once from trusted host configuration, outside the client's tool interface."""
    try:
        _id(order_id)
    except ValueError:
        raise denied() from None
    if role not in ("support", "qa") or not build or (role == "support" and ui_url is not None):
        raise denied()
    knowledge = product_knowledge()
    states = next(e.states for e in knowledge.entities if e.id == "order")
    # A newly cataloged capability must never expand an existing role.
    features = {f.id: f.operations for f in knowledge.features if f.entity == "order"}
    reads = features.get("order.read", ())
    if "orders.get" not in reads or (
        role == "qa" and ("orders.list" not in reads or "orders.cancel" not in features.get("order.cancel", ()))
    ):
        raise denied()
    subject = ("order-id", order_id)
    scope = {"build": build} if role == "qa" else {}

    def order(response):
        return _order(_body(response), order_id, states) | scope

    def inventory(response):
        # The lab list is complete and unpaginated. Never expose other orders.
        body = _body(response)
        if set(body) != {"orders"} or not isinstance(body["orders"], list):
            raise ValueError("Expected the complete lab inventory")
        rows = body["orders"]
        ids = [_id(item["id"]) for item in rows]
        if len(set(ids)) != len(ids) or order_id not in ids:
            raise ValueError("Incomplete order inventory")
        fingerprint = hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()
        return _order(rows[ids.index(order_id)], order_id, states) | scope | {"inventory": fingerprint}

    def page(response):
        if response["url"] != ui_url or not response["page_id"]:
            raise ValueError("Unexpected Orders page")
        return {"page_id": response["page_id"], **scope}

    def navigate(response):
        if response["status_code"] != 200:
            raise ValueError("Incomplete navigation")
        return page(response)

    def observe(response):
        if response["text_truncated"] or response["elements_truncated"] or not response["snapshot_id"]:
            raise ValueError("Incomplete UI")
        # Correlate the visible row with its own control. A notice containing a UUID is insufficient.
        matches = []
        for element in response["elements"]:
            name = element.get("name", "")
            if name.startswith("Cancel order "):
                title = re.escape(name.removeprefix("Cancel order "))
                pattern = rf"(?<!\S){title}\s+{re.escape(order_id)}\s+(\S+)\s+Cancel order\b"
                matches.extend(re.findall(pattern, response["text"]))
        if len(matches) != 1 or matches[0] not in states:
            raise ValueError("Missing or ambiguous order row")
        return page(response) | {"id": order_id, "status": matches[0], "snapshot_id": response["snapshot_id"]}

    grants = [OperationGrant("orders.get", order, subject)]
    if role == "qa":
        grants.extend(
            [
                OperationGrant("orders.list", inventory),
                OperationGrant("orders.cancel", order, subject, mutating=True),
            ]
        )
        if ui_url is not None:
            grants.extend(
                [
                    OperationGrant("browser.navigate", navigate, ("url", ui_url), mutating=True),
                    OperationGrant("browser.observe", observe),
                    OperationGrant("browser.screenshot", lambda response: response),
                ]
            )
    return WorkspaceAccess(
        project, knowledge.product, tuple(grants), evidence=role == "qa", artifacts=ui_url is not None
    )
