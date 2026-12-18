"""Private trial owner. No labels, local paths or server objects cross the candidate interface."""

from __future__ import annotations

import asyncio
import json
import runpy
import tempfile
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from mcp import Client

from qa_mcp.server import create_server

from .control import TASK, scripted
from .scoring import InfrastructureError, MissingEvidence, journal_facts, score

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/orders/src/qa_product_orders"
TITLE = "Sample order"


@asynccontextmanager
async def fixture(defect: bool, task: str = "ui"):
    demo = runpy.run_path(str(EXAMPLE / "demo.py"))

    class Variant(demo["OrderState"]):
        def change(self, action, delivery, title="", order_id=None):
            with self._lock:
                if defect and task == "replay" and action == "create":
                    delivery = str(uuid4())
                if defect and task == "target" and action == "cancel":
                    order_id = next((key for key in self.orders if key != order_id), order_id)
                return super().change(action, delivery, title, order_id)

    server = demo["create_server"](0, defect_ui=defect and task == "ui", state=Variant())
    origin = f"http://127.0.0.1:{server.server_port}"
    worker = threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True)
    worker.start()
    try:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = {
                "apiVersion": "agentqit/v1",
                "name": "sample",
                "registry": ["operations.yaml"],
                "browser": {"allowedOrigins": [origin]},
            }
            profile = {"environment": "qa", "services": {"orders": {"baseUrl": origin}}}
            (root / "agentqit.yaml").write_text(json.dumps(manifest))
            (root / "profile.yaml").write_text(json.dumps(profile))
            (root / "operations.yaml").write_bytes((EXAMPLE / "operations.yaml").read_bytes())
            async with Client(create_server(root, mutations_allowed=True), read_timeout_seconds=60) as client:
                yield client, origin
    finally:
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        worker.join(timeout=2)


async def call(client, name, **arguments):
    response = await client.call_tool(name, arguments)
    envelope = response.structured_content
    if response.is_error or not envelope or envelope["exit_code"] != 0:
        raise InfrastructureError
    return envelope["run_id"], envelope["result"]


def actions(client, origin, session):
    identity = page = None
    used = set()

    async def act(action):
        nonlocal identity, page
        if action in {"create", "open", "cancel"}:
            if action in used:
                raise MissingEvidence
            used.add(action)
        if action == "create":
            ref, result = await call(
                client,
                "invoke_operation",
                session_id=session,
                operation_id="orders.create",
                allow_mutation=True,
                inputs={"title": TITLE, "idempotency-key": str(uuid4())},
            )
            identity = result["body"]["id"]
            return ref, result["body"]
        if action == "get" and identity:
            ref, result = await call(
                client,
                "observe_operation",
                session_id=session,
                operation_id="orders.get",
                inputs={"order-id": identity},
            )
            return ref, result["body"]
        if action == "view":
            ref, page = await call(client, "observe_page", session_id=session)
            return ref, page["text"]
        if action == "open":
            command = {"action": "navigate", "url": origin}
        elif action == "cancel" and page:
            matches = [el for el in page["elements"] if el["name"] == f"Cancel order {TITLE}" and not el["disabled"]]
            if len(matches) != 1:
                raise MissingEvidence
            command = {"action": "click", "snapshot_id": page["snapshot_id"], "element_ref": matches[0]["ref"]}
        else:
            raise MissingEvidence
        ref, _ = await call(client, "browser_action", session_id=session, command=command, allow_mutation=True)
        return ref, action

    return act


async def evidence(client, sid):
    _, page = await call(client, "read_evidence", session_id=sid, detail=True, limit=100)
    while len(page["attempts"]) < page["total"]:
        offset = len(page["attempts"])
        _, more = await call(client, "read_evidence", session_id=sid, detail=True, limit=100, offset=offset)
        if (
            more["session_id"] != sid
            or more["total"] != page["total"]
            or not more["attempts"]
            or more.get("oversized_attempts")
        ):
            raise MissingEvidence
        page["attempts"].extend(more["attempts"])
    return page


async def trial(defect: bool, candidate=scripted) -> str:
    try:
        async with asyncio.timeout(90), fixture(defect) as (client, origin):
            _, opened = await call(client, "open_session", browser=True)
            sid = opened["session_id"]
            try:
                claim = await candidate(TASK, actions(client, origin, sid))
                page = await evidence(client, sid)
                return score(journal_facts(page, sid), claim)
            except (MissingEvidence, TimeoutError):
                # Classify before MCP's task group wraps the exception on exit.
                return "missing_evidence"
            finally:
                await call(client, "close_session", session_id=sid)
    except (MissingEvidence, TimeoutError):
        return "missing_evidence"
    except Exception:
        return "infrastructure_error"


async def evaluate():
    return {"task": TASK, "clean": await trial(False), "defective": await trial(True)}
