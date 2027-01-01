"""Exercise cancellation requirement 2 using prepared Orders observations only."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import typer

from examples.orders.src.qa_product_orders import ROOT, product_knowledge
from examples.orders.src.qa_product_orders.access import orders_access
from qa_autonomous.adapters.cycles import SQLiteCycles
from qa_autonomous.core.state import after
from qa_autonomous.feature.audit import Report
from qa_autonomous.feature.cycle import drive
from qa_autonomous.feature.cycle_state import Check, Profile, Request, Sample, Ticket
from qa_autonomous.feature.workflow import Review
from qa_autonomous.sdk.design import Binding, Feature, Objective, Source
from qa_autonomous.sdk.messages import digest, rejected
from qa_cli.auto_commands import _execute
from qa_runtime.browser_catalog import include_browser_operations
from qa_runtime.registry import OperationRegistry

PROJECT = "orders"
ORDER = "00000000-0000-4000-8000-000000000002"
UI = "https://orders.example.invalid/"
GOAL = "cancel-order"


@dataclass(frozen=True)
class Orders:
    profile: Profile
    visible: str | None

    async def read(self, ticket: Ticket) -> Sample:
        access = orders_access(PROJECT, "qa", ORDER, build=self.profile.build, ui_url=UI)
        operation = ticket.binding.operation
        grant = access.require(operation, {"order-id": ORDER})
        if grant.mutating or ticket.subject != ORDER or ticket.build != self.profile.build:
            raise rejected("SCOPE_MISMATCH")

        def response(body):
            return grant.project_result({"status_code": 200, "body": body})

        initial = {"id": ORDER, "status": "CREATED"}
        final = {"id": ORDER, "status": "CANCELLED"}
        if operation == "orders.list":
            before = response({"orders": [initial]})
            after_cancel = response({"orders": [final]})
            value = (
                before["status"] == "CREATED"
                and after_cancel["status"] == "CANCELLED"
                and before["inventory"] == after_cancel["inventory"]
            )
        elif operation == "orders.get":
            value = response(final)["status"]
        elif operation == "browser.observe":
            if self.visible is None:
                raise rejected("UI_UNAVAILABLE")
            page = grant.project_result(
                {
                    "page_id": "orders",
                    "snapshot_id": uuid4().hex,
                    "url": UI,
                    "text": f"Sample {ORDER} {self.visible} Cancel order",
                    "text_truncated": False,
                    "elements_truncated": False,
                    "elements": [{"name": "Cancel order Sample"}],
                }
            )
            value = page["status"]
        else:
            raise rejected("SCOPE_MISMATCH")
        return Sample(
            ticket=ticket, value=value, observed_at=ticket.issued_at, valid_until=after(ticket.issued_at, 300)
        )


def prepared(case: str) -> Orders:
    states = {"pass": "CANCELLED", "defect": "CREATED", "missing": None}
    if case not in states:
        raise rejected("UNKNOWN_CASE", "Choose pass, defect or missing.")
    knowledge = product_knowledge()
    rule = next(s for s in knowledge.sources if s.id == "orders-requirements")
    text = (ROOT / "requirements.md").read_text().split("\n2. ")[1].split("\n3. ")[0]
    catalog = ROOT / "operations.yaml"
    registry = include_browser_operations(OperationRegistry.load(catalog))
    build = f"prepared-{case}-v1"
    checks = tuple(
        Check(
            binding=Binding(capability=key, operation=op, definition_sha256=digest(registry.get(op))), expected=expected
        )
        for key, op, expected in (
            ("inventory", "orders.list", True),
            ("api", "orders.get", "CANCELLED"),
            ("ui", "browser.observe", "CANCELLED"),
        )
    )
    feature = Feature(
        schema="qa.feature/v1",
        key=GOAL,
        title="Check cancellation of one prepared order",
        revision=rule.checksum_sha256,
        sources=(
            Source(ref="req-2", kind="requirement", revision=rule.checksum_sha256, excerpt=" ".join(text.split())),
            Source(ref="fixture", kind="change", revision=build, excerpt="Prepared Orders cancellation state."),
        ),
        objectives=tuple(
            Objective(name=c.binding.capability, source="req-2", capability=c.binding.capability, factors=())
            for c in checks
        ),
    )
    return Orders(
        Profile(
            project=PROJECT,
            subject=ORDER,
            build=build,
            catalog=digest([digest(op) for op in registry.operations()]),
            feature=feature,
            checks=checks,
        ),
        states[case],
    )


async def review(screen: Report) -> Review | None:
    if screen.gaps or any(not r.evidence or r.verdict == "INCONCLUSIVE" for r in screen.checks):
        return None
    return Review(snapshot=digest(screen), decision="approve")


def main(
    state: Annotated[Path, typer.Option()],
    request_id: Annotated[str, typer.Option()],
    case: str = "pass",
    goal: str = GOAL,
    steps: int | None = None,
    wait: bool = False,
    cancel: bool = False,
    report: bool = False,
):
    """Start, resume, cancel or read a prepared Orders run by request ID."""

    async def perform():
        store = SQLiteCycles(state)
        if sum((report, wait, cancel)) > 1 or (steps is not None and (report or wait or cancel)):
            raise rejected("INVALID_CONTROL", "Choose one run control at a time.")
        if report:
            return await store.report(PROJECT, request_id)
        orders = prepared(case)
        request = Request(schema="qa.cycle/v1", project=PROJECT, request_id=request_id, goal=goal)
        run = await drive(
            store, request, orders.profile, orders.read, review, steps=steps, ready=not wait, cancel=cancel
        )
        return run.summary() | {"verdict": run.snapshot()["verdict"] if run.terminal else None}

    _execute("orders-cycle", perform(), "json")


if __name__ == "__main__":
    typer.run(main)
