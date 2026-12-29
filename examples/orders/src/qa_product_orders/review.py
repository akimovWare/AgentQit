"""Review a cancelled order offline with the installed Orders plugin."""

import argparse
import asyncio
import json
from dataclasses import asdict, dataclass

from qa_runtime.api import AgentQit, CommandResult, ResultStatus
from qa_runtime.models import ExecutionContext, HttpRequest, HttpResult

from .demo import OrderState
from .embedded import orders_workspace
from .reassessment import Check, Fact, Scope

ORDER_ID = "00000000-0000-4000-8000-000000000042"
TITLE = "Blue notebook"
BUILD = "lab-1"
API = Scope("API", BUILD, ORDER_ID)
UI = Scope("UI", BUILD, ORDER_ID)
EXPECTED = "CANCELLED"  # Orders requirement 2, independent of the API response.


@dataclass
class InMemoryOrders:
    """Route just two catalog operations to the same synthetic order. No sockets."""

    state: OrderState

    async def send(self, request: HttpRequest, context: ExecutionContext) -> HttpResult:
        url = f"https://orders.example.invalid/api/orders/{ORDER_ID}"
        if request.method == "POST" and request.url == url + "/cancel":
            body = self.state.change("cancel", request.headers["idempotency-key"], order_id=ORDER_ID)
        elif request.method == "GET" and request.url == url:
            body = self.state.snapshot(ORDER_ID)
        else:
            raise ValueError("Unexpected Orders request")
        return HttpResult(status_code=200, body=body)

    async def aclose(self) -> None:
        pass


async def cancel_and_read() -> tuple[Fact, Fact]:
    """Bind the API fact to the exact read in Session.evidence, never the write receipt."""
    state = OrderState()
    state.orders[ORDER_ID] = {"id": ORDER_ID, "title": TITLE, "status": "CREATED"}
    with orders_workspace() as root:
        async with AgentQit(root, env={}, mutations_allowed=True, http_factory=lambda: InMemoryOrders(state)) as client:
            async with client.session() as session:
                cancel = await session.invoke(
                    "orders.cancel", {"order-id": ORDER_ID, "idempotency-key": "cancel-42"}, allow_mutation=True
                )
                if cancel.status != ResultStatus.SUCCESS:
                    raise RuntimeError("Cancellation did not complete. Stopping without retry.")
                read = await session.observe("orders.get", {"order-id": ORDER_ID})
            page = await session.evidence(detail=True)

    if page.status != ResultStatus.SUCCESS or page.result["session_id"] != session.id or page.result["total"] != 2:
        raise RuntimeError("Expected two attempts in this session.")
    attempts = {item["attempt_id"]: item for item in page.result["attempts"]}

    def recorded(sequence: int, operation: str, result: CommandResult) -> Fact:
        if result.status != ResultStatus.SUCCESS or len(result.evidence) != 1:
            raise RuntimeError(f"Missing evidence for {operation}.")
        item = attempts.get(result.evidence[0])
        if (
            not item
            or item["operation_id"] != operation
            or item.get("input", {}).get("order-id") != ORDER_ID
            or not item.get("result")
            or CommandResult.model_validate(item["result"]) != result
        ):
            raise RuntimeError(f"Unmatched evidence for {operation}.")
        response = item["result"]["result"]
        if response["status_code"] != 200 or response["body"]["id"] != ORDER_ID:
            raise RuntimeError(f"Unexpected response for {operation}.")
        # Each operation occurs exactly once, so its name is a stable local reference.
        return Fact(API, sequence, operation, response["body"]["status"])

    return recorded(1, "orders.cancel", cancel), recorded(2, "orders.get", read)


def review(action: Fact, api_fact: Fact) -> dict:
    if (
        action.ref != "orders.cancel"
        or api_fact.ref != "orders.get"
        or action.scope != API
        or api_fact.scope != API
        or not 0 < action.sequence < api_fact.sequence
    ):
        raise ValueError("Expected orders.cancel followed by orders.get for this order and build.")
    api = Check(API, EXPECTED).observe(api_fact)
    ui = Check(UI, EXPECTED)
    stages = []
    for sequence, status in enumerate(("CANCELLED", "CREATED", "CREATED", "CREATED"), start=1):
        previous = ui
        ui = ui.observe(Fact(UI, sequence, f"UI-{sequence}", status))
        if ui.verdict == previous.verdict:
            continue
        results = (api.verdict, ui.verdict)
        passed = results.count("PASS")
        resolved = len(results) - results.count("INCONCLUSIVE")
        verdict = "FAIL" if "FAIL" in results else "INCONCLUSIVE" if "INCONCLUSIVE" in results else "PASS"
        stages.append(
            dict(
                ref=ui.history[-1].fact.ref,
                api=api.verdict,
                ui=ui.verdict,
                resolved=resolved,
                passed=passed,
                total=len(results),
                verdict=verdict,
            )
        )
    return {
        "expected": EXPECTED,
        "action": asdict(action),
        "sources": {"API": "Session.evidence (in-memory Orders)", "UI": "synthetic snapshots"},
        "journal": [asdict(step) for step in (*api.history, *ui.history)],
        "stages": stages,
    }


def render(report: dict) -> str:
    lines = [
        f"Orders | {TITLE} | {BUILD} | Expected {report['expected']}",
        f"API: {report['sources']['API']}   UI: {report['sources']['UI']}",
        f"One write: {report['action']['ref']} returned {report['action']['value']}.",
        "",
        "After    API     UI              Resolved   Passed   Verdict",
    ]
    for row in report["stages"]:
        lines.append("{ref:<9}{api:<8}{ui:<16}{resolved}/{total}        {passed}/{total}      {verdict}".format(**row))
    lines.append("")
    for entry in report["journal"]:
        fact = entry["fact"]
        lines.append(f"{fact['ref']:<12} {fact['value']:<10} {entry['reason']}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Print the stages and decision journal as JSON.")
    args = parser.parse_args()
    report = review(*asyncio.run(cancel_and_read()))
    print(json.dumps(report, indent=2) if args.json else render(report))


if __name__ == "__main__":
    main()
