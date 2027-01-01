"""One synthetic order, two independent owners. Only the browser test uses loopback."""

from __future__ import annotations

import base64
import json
import os
import threading
from importlib.metadata import EntryPoint
from uuid import uuid4

import anyio
import pytest
from mcp import Client

from examples.autonomous.orders_qa import review_cancellation
from examples.orders.src.qa_product_orders.access import orders_access, read_fact
from examples.orders.src.qa_product_orders.demo import OrderState
from examples.orders.src.qa_product_orders.demo import create_server as orders_server
from qa_mcp.server import create_server
from qa_runtime.api import AgentQit, CommandResult, RuntimeFailure
from qa_runtime.application import WorkspaceApplication
from qa_runtime.models import HttpResult
from qa_runtime.workspace import Workspace

pytestmark = pytest.mark.anyio
ORDER = "00000000-0000-4000-8000-000000000042"
OTHER = "00000000-0000-4000-8000-000000000099"
GET = {"order-id": ORDER}
CANCEL = {**GET, "idempotency-key": "once"}
UI = "https://orders.example.invalid/"
PNG = b"\x89PNG\r\n\x1a\nsynthetic"
BUILD = "lab-3"


class Lab:
    def __init__(self):
        self.state = OrderState()
        self.state.orders[ORDER] = {"id": ORDER, "title": "private-title", "status": "CREATED"}
        self.calls = []
        self.bad_reply = {}
        self.stale_ui = False
        self.extra_order = False

    async def send(self, request, context):
        self.calls.append((request.method, request.headers["Authorization"]))
        if request.url == UI + "api/orders":
            body = {"orders": self.state.snapshot()}
        elif request.url == UI + "api/orders/" + ORDER + "/cancel":
            body = self.state.change("cancel", request.headers["idempotency-key"], order_id=ORDER) | self.bad_reply
            if self.extra_order:
                self.state.orders[OTHER] = {"id": OTHER, "status": "CREATED"}
        else:
            assert request.url == UI + "api/orders/" + ORDER
            body = self.state.snapshot(ORDER) | self.bad_reply
        return HttpResult(status_code=200, headers={"x-note": "private-header"}, body=body)

    async def start(self):
        pass

    async def execute(self, command, secret=None):
        page = {"url": UI, "page_id": "page_one"}
        if command.action == "navigate":
            return page | {"status_code": 200}
        assert command.action == "observe"
        status = "CREATED" if self.stale_ui else self.state.snapshot(ORDER)["status"]
        return page | {
            "snapshot_id": uuid4().hex,
            "text_truncated": False,
            "elements_truncated": False,
            "elements": [{"name": "Cancel order private-title"}],
            "text": f"private-title {ORDER} {status} Cancel order",
        }

    async def screenshot(self, page_id=None):
        return "page_one", PNG

    async def aclose(self):
        pass


@pytest.fixture(params=["file", "sqlite"])
def owners(request, tmp_path, monkeypatch):
    point = EntryPoint("orders", "examples.orders.src.qa_product_orders:product_plugin", "qa_runtime.products")
    monkeypatch.setattr("qa_runtime.plugins.entry_points", lambda **kw: [point] if point.matches(**kw) else [])
    lab = Lab()
    for role in ("support", "qa"):
        root = tmp_path / role
        root.mkdir()
        (root / "agentqit.yaml").write_text(
            json.dumps(
                {
                    "apiVersion": "agentqit/v1",
                    "name": "shop",
                    "product": "orders",
                    "sessions": {"evidenceBackend": request.param},
                    "browser": {"allowedOrigins": [UI]},
                    "auth": {"service": {"kind": "bearer", "credentialRef": role + "/key"}},
                }
            )
        )
        (root / "profile.yaml").write_text(
            json.dumps(
                {
                    "environment": "qa",
                    "services": {"orders": {"baseUrl": UI.rstrip("/"), "authRef": "service"}},
                    "credentials": {"provider": "env", "bindings": {role + "/key": "ORDERS_KEY"}},
                }
            )
        )

    def options(role):
        return dict(
            env={"ORDERS_KEY": "synthetic-" + role},
            http_factory=lambda: lab,
            browser_factory=lambda *_: lab,
            access=orders_access("shop", role, ORDER, build=BUILD, ui_url=UI if role == "qa" else None),
        )

    def python(role, *, mutations=True):
        return AgentQit(tmp_path / role, mutations_allowed=mutations, **options(role))

    def mcp(role):
        config = options(role)

        def factory(workspace, allowed):
            return WorkspaceApplication(workspace, mutations_allowed=allowed, **config)

        return Client(create_server(tmp_path / role, mutations_allowed=True, application_factory=factory))

    return lab, python, mcp


def review(page, session, **kwargs):
    return review_cancellation(page, session_id=session, order_id=ORDER, build=BUILD, **kwargs)


async def cancel_once(session):
    assert (await session.observe("orders.list")).exit_code == 0
    receipt = await session.invoke("orders.cancel", CANCEL, allow_mutation=True)
    assert receipt.exit_code == 0
    with pytest.raises(RuntimeFailure):
        read_fact(receipt, ORDER)
    observed = await session.observe("orders.get", GET)
    assert (await session.observe("orders.list")).exit_code == 0
    return read_fact(observed, ORDER)


async def refresh(session):
    assert (await session.invoke("browser.navigate", {"url": UI}, allow_mutation=True)).exit_code == 0
    assert (await session.observe("browser.observe")).exit_code == 0


async def test_python_owners_isolate_reads_writes_and_artifacts(owners, tmp_path):
    lab, python, _ = owners
    async with python("qa") as qa, python("support") as support:
        assert [op.id for op in (await support.search()).operations] == ["orders.get"]
        assert (await support.search(mutating=True)).total == 0
        assert (await support.describe("orders.get")).id == "orders.get"
        with pytest.raises(RuntimeFailure, match="grant"):
            await support.describe("orders.cancel")
        with pytest.raises(RuntimeFailure, match="grant"):
            async with support.session(browser=True):
                pytest.fail("browser opened")
        async with qa.session(browser=True) as a, support.session() as b:
            assert a.id != b.id
            for result in (
                await support.plan("orders.get", {"order-id": OTHER}),
                await b.observe("orders.get", {"order-id": OTHER}),
                await b.invoke("orders.get", {}),
                await b.invoke("orders.cancel", CANCEL, allow_mutation=True),
                await b.observe("orders.list"),
                await b.checkpoint("orders.get"),
                await a.invoke("orders.cancel", CANCEL | {"order-id": OTHER}, allow_mutation=True),
                await a.invoke("browser.navigate", {"url": UI + "other"}, allow_mutation=True),
            ):
                assert result.error.code == "ACCESS_DENIED" and result.error.execution_outcome == "not_sent"
            assert not lab.calls
            expected = await cancel_once(a)
            read = await b.observe("orders.get", GET)
            assert read.result == {"id": ORDER, "status": "CANCELLED"}
            fact = read_fact(read, ORDER)
            assert fact.status == expected.status and fact.attempt_id != expected.attempt_id
            assert "private-" not in read.model_dump_json()
            assert (await b.evidence(detail=True)).error.code == "ACCESS_DENIED"
            assert review(await a.evidence(detail=True), a.id).gaps == ("ui",)
            await refresh(a)
            page = await a.evidence(detail=True)
            assert review(page, a.id).verdict == "PASS"
            assert review(page, a.id, require_screenshot=True).gaps == ("screenshot",)
            shot = await a.observe("browser.screenshot")
            artifact_id = shot.result["artifact"]["id"]
            with pytest.raises(RuntimeFailure, match="grant"):
                await b.read_artifact(artifact_id)
            assert lab.calls[-1] == ("GET", "Bearer synthetic-support")
            assert all(key == "Bearer synthetic-qa" for _, key in lab.calls[:-1])
        info, data = await a.read_artifact(artifact_id)
        assert info.session_id == a.id and data == PNG
        page = await a.evidence(detail=True)
        assert review(page, a.id, require_screenshot=True).verdict == "PASS"
        assert "private-" not in page.model_dump_json()
        assert expected.attempt_id in review(page, a.id).attempts
        assert fact.attempt_id not in review(page, a.id).attempts
        assert not b.close_result.result["artifacts"] and "journal" not in b.close_result.result
        for path in (tmp_path / "support" / ".agentqit").rglob("*"):
            if path.is_file():
                assert b"private-" not in path.read_bytes()


async def tool(client, name, **args):
    answer = await client.call_tool(name, args)
    assert "private-" not in str(answer)
    assert json.loads(answer.content[0].text) == answer.structured_content
    return CommandResult.model_validate(answer.structured_content)


async def test_mcp_and_python_agree_and_guessing_a_session_never_grants_access(owners):
    lab, python, mcp = owners
    async with mcp("qa") as qa, mcp("support") as support, python("support") as host, host.session() as local:
        a = (await tool(qa, "open_session", browser=True)).result
        b = (await tool(support, "open_session")).result
        assert "journal" not in a and "journal" not in b
        sid = a["session_id"]
        own = b["session_id"]
        assert (await tool(support, "search_operations")).result["total"] == 1
        assert (await tool(support, "search_operations", mutating=True)).result["total"] == 0
        assert (await tool(qa, "search_operations", query="orders.cancel")).result["total"] >= 1
        for result in (
            await tool(support, "describe_operation", operation_id="orders.cancel"),
            await tool(
                support,
                "invoke_operation",
                operation_id="orders.cancel",
                inputs=CANCEL,
                session_id=own,
                allow_mutation=True,
            ),
            await tool(
                support, "observe_operation", operation_id="orders.get", inputs={"order-id": OTHER}, session_id=own
            ),
            await tool(support, "observe_operation", operation_id="orders.get", inputs=GET, session_id=sid),
            await tool(support, "observe_operation", operation_id="orders.get", inputs=GET),
            await tool(support, "open_session", browser=True),
        ):
            assert result.error and result.error.execution_outcome == "not_sent"
        assert not lab.calls

        async def observe(op, inputs=None):
            return await tool(qa, "observe_operation", operation_id=op, inputs=inputs or {}, session_id=sid)

        await observe("orders.list")
        receipt = await tool(
            qa, "invoke_operation", operation_id="orders.cancel", inputs=CANCEL, session_id=sid, allow_mutation=True
        )
        assert receipt.exit_code == 0
        first = read_fact(await observe("orders.get", GET), ORDER)
        await observe("orders.list")
        remote = await tool(support, "observe_operation", operation_id="orders.get", inputs=GET, session_id=own)
        direct = await local.observe("orders.get", GET)
        assert remote.result == direct.result == {"id": ORDER, "status": "CANCELLED"}
        facts = [first, read_fact(remote, ORDER), read_fact(direct, ORDER)]
        assert {fact.status for fact in facts} == {"CANCELLED"} and len({f.attempt_id for f in facts}) == 3
        page = await tool(qa, "read_evidence", session_id=sid, detail=True)
        assert review(page, sid).verdict == "INCONCLUSIVE"
        await tool(qa, "browser_action", command={"action": "navigate", "url": UI}, session_id=sid, allow_mutation=True)
        await tool(qa, "observe_page", session_id=sid)
        shot = await qa.call_tool("screenshot", {"session_id": sid})
        assert base64.b64decode(shot.content[1].data) == PNG
        artifact = shot.structured_content["result"]["artifact"]["id"]
        for name in ("session_info", "read_evidence", "screenshot", "close_session"):
            blocked = await support.call_tool(name, {"session_id": sid})
            assert blocked.is_error and len(blocked.content) == 1 and artifact not in str(blocked)
        assert (await tool(support, "read_evidence", session_id=own, detail=True)).error.code == "ACCESS_DENIED"
        assert (await tool(support, "session_info", session_id=own)).result["artifacts"] == []
        page = await tool(qa, "read_evidence", session_id=sid, detail=True)
        assert review(page, sid, require_screenshot=True).verdict == "PASS"
        assert [method for method, _ in lab.calls].count("POST") == 1


@pytest.mark.parametrize("invalid", [{"id": OTHER}, {"status": "private-state"}, {"id": None}])
async def test_http_200_is_not_a_fact_for_a_different_or_malformed_order(owners, invalid):
    lab, python, mcp = owners
    lab.bad_reply = invalid
    async with python("qa") as host, host.session() as qa, mcp("support") as support:
        direct = await qa.observe("orders.get", GET)
        sid = (await tool(support, "open_session")).result["session_id"]
        remote = await tool(support, "observe_operation", session_id=sid, operation_id="orders.get", inputs=GET)
        for result in (direct, remote):
            assert result.error.code == "INVALID_OBSERVATION" and result.result is None
            assert len(result.evidence) == 1
            with pytest.raises(RuntimeFailure, match="recorded"):
                read_fact(result, ORDER)
        page = await qa.evidence(detail=True)
        (row,) = page.result["attempts"]
        assert row["attempt_id"] == direct.evidence[0] and CommandResult.model_validate(row["result"]) == direct
        assert OTHER not in page.model_dump_json() and "private-" not in page.model_dump_json()


@pytest.mark.parametrize(
    "damage", ["wrong-id", "wrong-build", "wrong-session", "unrelated-attempt", "missing-ui", "receipt", "partial"]
)
async def test_incomplete_or_unrelated_evidence_cannot_pass(owners, damage):
    _, python, _ = owners
    async with python("qa") as host, host.session(browser=True) as session:
        await cancel_once(session)
        await refresh(session)
        page = await session.evidence(detail=True)
        assert review(page, session.id).verdict == "PASS"
        rows = page.result["attempts"]
        ui = rows[-1]["result"]
        if damage == "wrong-id":
            ui["result"]["id"] = OTHER
        elif damage == "wrong-build":
            ui["result"]["build"] = "old"
        elif damage == "wrong-session":
            page.result["session_id"] = "foreign"
        elif damage == "unrelated-attempt":
            ui["evidence"] = [rows[0]["attempt_id"]]
        elif damage == "missing-ui":
            rows.pop()
            page.result["total"] -= 1
        elif damage == "receipt":
            rows[2] = rows[1]
        elif damage == "partial":
            page.result["total"] += 1
        assert review(page, session.id).verdict == "INCONCLUSIVE"


async def test_stable_ui_defect_requires_fresh_reads_without_repeating_cancellation(owners):
    lab, python, _ = owners
    lab.stale_ui = True
    async with python("qa") as host, host.session(browser=True) as session:
        await cancel_once(session)
        for expected in ["INCONCLUSIVE", "INCONCLUSIVE", "FAIL"]:
            await refresh(session)
            page = await session.evidence(detail=True)
            assert review(page, session.id).verdict == expected
        assert [method for method, _ in lab.calls].count("POST") == 1
        rows = page.result["attempts"]
        rows[-1]["result"]["result"]["snapshot_id"] = rows[-3]["result"]["result"]["snapshot_id"]
        assert review(page, session.id).verdict == "INCONCLUSIVE"


async def test_creating_an_extra_order_breaks_cancellation_even_if_both_statuses_match(owners):
    lab, python, _ = owners
    lab.extra_order = True
    async with python("qa") as host, host.session(browser=True) as session:
        await cancel_once(session)
        await refresh(session)
        page = await session.evidence(detail=True)
        assert review(page, session.id).verdict == "FAIL" and OTHER not in page.model_dump_json()


async def test_scope_never_grants_mutation_or_authorizes_another_project(owners, tmp_path):
    lab, python, _ = owners
    async with python("qa", mutations=False) as host, host.session() as session:
        denied = await session.invoke("orders.cancel", CANCEL, allow_mutation=True)
        assert denied.error.code == "HOST_MUTATION_BLOCKED"
    async with python("qa") as host, host.session() as session:
        denied = await session.invoke("orders.cancel", CANCEL)
        assert denied.error.execution_outcome == "not_sent"
    assert not lab.calls
    workspace = Workspace.load(tmp_path / "support")
    with pytest.raises(RuntimeFailure, match="grant"):
        WorkspaceApplication(workspace, access=orders_access("unrelated", "support", ORDER, build=BUILD))
    with pytest.raises(RuntimeFailure, match="grant"):
        orders_access("shop", "other", ORDER, build=BUILD)


@pytest.mark.browser
@pytest.mark.skipif(os.environ.get("AGENTQIT_BROWSER_TESTS") != "1", reason="requires Chromium")
async def test_scoped_mcp_and_python_against_the_packaged_ui(owners, tmp_path, monkeypatch):
    lab, _, _ = owners
    lab.state.orders[ORDER]["status"] = "CANCELLED"
    server = orders_server(0, state=lab.state)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("ORDERS_KEY", "synthetic-support")
    try:
        for role in ("qa", "support"):
            for file in ("agentqit.yaml", "profile.yaml"):
                path = tmp_path / role / file
                path.write_text(path.read_text().replace(UI.rstrip("/"), origin))
        policy = orders_access("shop", "support", ORDER, build=BUILD)
        client = Client(create_server(tmp_path / "support", access=policy))
        async with (
            client as support,
            AgentQit(
                tmp_path / "qa",
                env={"ORDERS_KEY": "synthetic-qa"},
                mutations_allowed=True,
                access=orders_access("shop", "qa", ORDER, build=BUILD, ui_url=origin + "/"),
            ) as qa,
            qa.session(browser=True) as session,
        ):
            assert "screenshot" not in {t.name for t in (await support.list_tools()).tools}
            sid = (await tool(support, "open_session")).result["session_id"]
            result = await tool(support, "observe_operation", operation_id="orders.get", inputs=GET, session_id=sid)
            assert read_fact(result, ORDER).status == "CANCELLED"
            assert (await session.invoke("browser.navigate", {"url": origin + "/"}, allow_mutation=True)).exit_code == 0
            with anyio.fail_after(10):
                while True:
                    view = await session.observe("browser.observe")
                    if not view.error:
                        break
                    assert view.error.code == "INVALID_OBSERVATION"
                    await anyio.sleep(0.05)
            assert view.result["id"] == ORDER and view.result["status"] == result.result["status"]
            assert "private-title" not in view.model_dump_json()
            shot = await session.observe("browser.screenshot")
            meta, data = await session.read_artifact(shot.result["artifact"]["id"])
            assert data.startswith(PNG[:8]) and meta.session_id == session.id
            assert (
                await tool(support, "read_evidence", session_id=session.id, detail=True)
            ).error.code == "ACCESS_DENIED"
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


async def test_wrong_write_response_is_uncertain_and_never_retried(owners):
    lab, python, _ = owners
    lab.bad_reply = {"id": OTHER}
    async with python("qa") as host, host.session() as session:
        result = await session.invoke("orders.cancel", CANCEL, allow_mutation=True)
        assert result.error.execution_outcome == "unknown" and result.error.retry_advice == "read_state_first"
        assert result.result is None and len(result.evidence) == 1
        assert OTHER not in (await session.evidence(detail=True)).model_dump_json()
    assert lab.calls == [("POST", "Bearer synthetic-qa")]


async def test_late_ui_disagreement_reopens_a_pass(owners):
    lab, python, _ = owners
    async with python("qa") as host, host.session(browser=True) as session:
        await cancel_once(session)
        for stale, expected in [(False, "PASS"), (True, "INCONCLUSIVE"), (True, "INCONCLUSIVE"), (True, "FAIL")]:
            lab.stale_ui = stale
            await refresh(session)
            assert review(await session.evidence(detail=True), session.id).verdict == expected


async def test_a_single_status_read_only_answers_support(owners, tmp_path):
    lab, python, _ = owners
    lab.state.orders[ORDER]["status"] = "CANCELLED"
    async with python("qa") as qa, qa.session() as session:
        result = await session.observe("orders.get", GET)
        assert read_fact(result, ORDER).status == "CANCELLED"
        page = await session.evidence(detail=True)
        decision = review(page, session.id)
        assert decision.verdict == "INCONCLUSIVE" and "ui" in decision.gaps
        for bad in (
            result.model_copy(update={"evidence": []}),
            result.model_copy(update={"evidence": ["not-an-attempt"]}),
        ):
            with pytest.raises(RuntimeFailure, match="recorded"):
                read_fact(bad, ORDER)
    access = orders_access("shop", "support", ORDER, build=BUILD)
    with pytest.raises(RuntimeFailure) as exc:
        create_server(tmp_path / "support", access=access, application_factory=lambda w, m: WorkspaceApplication(w))
    assert exc.value.code == "AMBIGUOUS_ACCESS"
