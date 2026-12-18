"""Exercise real workspace composition with counted, local HTTP and database transports."""

from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace

import anyio
import asyncpg
import httpx
import pytest

from qa_runtime import application
from qa_runtime.adapters.httpx import HttpxAdapter
from qa_runtime.application import WorkspaceApplication
from qa_runtime.compiler import CatalogCompiler
from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.ports.product import ProductComponents, ProductPlugin
from qa_runtime.workspace import Workspace

pytestmark = pytest.mark.anyio


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    (tmp_path / "agentqit.yaml").write_text(
        json.dumps(
            {
                "apiVersion": "agentqit/v1",
                "name": "reuse",
                "registry": ["operations.yaml"],
                "auth": {"bearer": {"kind": "bearer", "credentialRef": "test/token"}},
            }
        )
    )
    (tmp_path / "profile.yaml").write_text(
        json.dumps(
            {
                "environment": "qa",
                "services": {"api": {"baseUrl": "https://api.invalid", "authRef": "bearer"}},
                "databases": {
                    "db": {
                        "dsn": "postgresql://db.invalid/test",
                        "usernameRef": "test/user",
                        "passwordRef": "test/pass",
                    }
                },
                "credentials": {
                    "provider": "env",
                    "bindings": {"test/token": "TOKEN", "test/user": "USER", "test/pass": "PASS"},
                },
            }
        )
    )
    (tmp_path / "operations.yaml").write_text(
        json.dumps(
            {
                "apiVersion": "qa.runtime/v1",
                "kind": "OperationRegistry",
                "operations": [
                    {"id": "read", "config": {"service": "api", "method": "GET", "path": "/items"}},
                    {"id": "write", "mutating": True, "config": {"service": "api", "method": "POST", "path": "/items"}},
                    {
                        "id": "query",
                        "kind": "db-query",
                        "config": {"database": "db", "statement": "SELECT 17", "fetch": "value"},
                    },
                ],
            }
        )
    )
    env = {"TOKEN": "synthetic-first", "USER": "synthetic-reader", "PASS": "synthetic-password"}
    state = SimpleNamespace(
        env=env,
        clients=[],
        requests=[],
        pools=[],
        builds=[],
        clock=0.0,
        block=False,
        started=anyio.Event(),
        resume=anyio.Event(),
    )

    class Client(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs, transport=httpx.MockTransport(self.reply), trust_env=False)
            self.closes = 0
            self.index = len(state.clients)
            state.clients.append(self)

        async def reply(self, request):
            state.requests.append(request)
            if request.method == "POST":
                raise httpx.ReadTimeout("uncertain write")
            if state.block:
                state.started.set()
                await state.resume.wait()
            return httpx.Response(
                200, json={"echo": request.headers["Authorization"]}, headers={"Set-Cookie": f"jar={self.index}"}
            )

        async def aclose(self):
            self.closes += 1
            await super().aclose()

    class Pool:
        def __init__(self, options):
            self.options = options
            self.closes = self.acquires = 0

        def acquire(self, **kwargs):
            self.acquires += 1
            return nullcontext(self)

        def transaction(self, *, readonly):
            assert readonly
            return nullcontext()

        async def fetchval(self, sql, **kwargs):
            await anyio.sleep(0)
            return 17

        async def close(self):
            self.closes += 1

        def terminate(self):
            raise AssertionError("unexpected termination")

    async def create_pool(**kwargs):
        await anyio.sleep(0)
        pool = Pool(kwargs)
        state.pools.append(pool)
        return pool

    original = application.build_runtime

    async def build(*args, **kwargs):
        await anyio.sleep(0)  # Make racing first callers contend on composition.
        runtime = await original(*args, **kwargs)
        state.builds.append(runtime)
        return runtime

    monkeypatch.setattr(application, "build_runtime", build)
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(asyncpg, "create_pool", create_pool)
    state.app = WorkspaceApplication(
        Workspace.load(tmp_path, env=env), env=env, session_clock=lambda: state.clock, mutations_allowed=True
    )
    state.sid = (await state.app.open_session()).result["session_id"]
    state.session = state.app.sessions._lookup(state.sid)
    try:
        yield state
    finally:
        state.resume.set()
        await state.app.aclose()
        assert all(client.closes == 1 for client in state.clients)
        assert all(pool.closes == 1 for pool in state.pools)


@pytest.mark.parametrize("name", ["read", "query"])
async def test_cold_race_reuses_one_owner_with_individual_contexts(harness, name):
    h = harness
    results = await asyncio.gather(*(h.app.invoke(name, {}, session_id=h.sid) for _ in range(8)))
    assert all(result.exit_code == 0 for result in results)
    assert (
        len({result.run_id for result in results}) == len({result.correlation.traceparent for result in results}) == 8
    )
    assert len(h.builds) == 1
    if name == "read":
        assert len(h.clients) == 1 and not h.clients[0].closes
        assert {request.headers["traceparent"] for request in h.requests} == {
            result.correlation.traceparent for result in results
        }
    else:
        assert len(h.pools) == 1 and h.pools[0].acquires == 8 and not h.pools[0].closes
    assert len(h.app.sessions.evidence(h.sid)["attempts"]) == 8
    assert (await h.app.close_session(h.sid)).exit_code == 0
    assert (await h.app.close_session(h.sid)).exit_code == 0
    assert (await h.app.invoke(name, {}, session_id=h.sid)).error.code == "SESSION_CLOSED"


async def test_cookie_redactor_and_credential_isolation_and_rotation(harness):
    h = harness
    other = (await h.app.open_session()).result["session_id"]
    for sid in (h.sid, h.sid, other):
        result = await h.app.invoke("read", {}, session_id=sid)
        assert result.result["body"]["echo"] == "Bearer ***"
    assert [req.headers.get("Cookie") for req in h.requests] == [None, "jar=0", None]
    assert h.builds[0]._redactor is not h.builds[1]._redactor
    h.env["TOKEN"] = "synthetic-second"
    assert (await h.app.invoke("read", {}, session_id=h.sid)).exit_code == 0
    assert h.requests[-1].headers["Authorization"] == "Bearer synthetic-second"
    assert "Cookie" not in h.requests[-1].headers and h.clients[0].closes == 1
    assert h.clients[1].closes == 0
    h.app.workspace.profile.services["api"].base_url = "https://other.invalid"
    assert (await h.app.invoke("read", {}, session_id=h.sid)).exit_code == 0
    assert h.requests[-1].url.host == "other.invalid" and h.clients[2].closes == 1
    h.app.workspace.registry.get("read").config["path"] = "/updated"
    assert (await h.app.invoke("read", {}, session_id=h.sid)).exit_code == 0
    assert h.requests[-1].url.path == "/updated" and h.clients[3].closes == 1


async def test_pool_tracks_identity_removal_rotation_and_session_boundary(harness):
    h = harness
    assert (await h.app.invoke("query", {}, session_id=h.sid)).result["value"] == 17
    other = (await h.app.open_session()).result["session_id"]
    assert (await h.app.invoke("query", {}, session_id=other)).exit_code == 0
    assert len(h.pools) == 2 and h.pools[0] is not h.pools[1]
    del h.env["PASS"]
    denied = await h.app.invoke("query", {}, session_id=h.sid)
    assert denied.error.code == "ENV_CREDENTIAL_UNAVAILABLE" and h.pools[0].closes == 1
    assert h.pools[0].acquires == 1 and h.pools[1].closes == 0
    h.env["PASS"] = "synthetic-rotated"
    assert (await h.app.invoke("query", {}, session_id=h.sid)).exit_code == 0
    assert len(h.pools) == 3 and h.pools[-1].options["password"] == h.env["PASS"]


async def test_retirement_and_shutdown_wait_for_active_leases(harness):
    h = harness
    h.block = True
    first = asyncio.create_task(h.app.invoke("read", {}, session_id=h.sid))
    await h.started.wait()
    assert (await h.app.close_session(h.sid)).error.code == "SESSION_BUSY"
    h.env["TOKEN"] = "synthetic-rotated"
    h.block = False
    assert (await h.app.invoke("read", {}, session_id=h.sid)).exit_code == 0
    assert len(h.clients) == 2 and not h.clients[0].closes
    shutdown = asyncio.create_task(h.app.aclose())
    await anyio.sleep(0)
    assert not shutdown.done() and not h.clients[1].closes
    assert (await h.app.invoke("read", {}, session_id=h.sid)).error.code == "APPLICATION_CLOSED"
    h.resume.set()
    assert (await first).exit_code == 0
    await shutdown
    assert [client.closes for client in h.clients] == [1, 1]


async def test_cancellation_drains_the_lease_without_replay(harness):
    h = harness
    h.block = True
    first = asyncio.create_task(h.app.invoke("read", {}, session_id=h.sid))
    await h.started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert h.clients[0].closes == 1 and h.session.active_calls == 0
    assert h.app.sessions.evidence(h.sid)["attempts"][0]["result"] is None
    assert len(h.requests) == 1
    h.block = False
    assert (await h.app.invoke("read", {}, session_id=h.sid)).exit_code == 0
    assert len(h.clients) == 2


async def test_offline_plans_and_uncertain_mutations_do_not_share_or_replay(harness):
    h = harness
    del h.env["TOKEN"]
    assert (await h.app.plan("read", {})).exit_code == (await h.app.check("read")).exit_code == 0
    assert not h.clients and not h.requests and not h.pools
    h.env["TOKEN"] = "synthetic-authorized"
    result = await h.app.invoke("write", {}, session_id=h.sid, allow_mutation=True)
    assert result.error.execution_outcome == "unknown" and result.error.retry_advice == "read_state_first"
    assert len(h.requests) == 1 and h.clients[0].closes == 1
    assert h.app.sessions.evidence(h.sid)["attempts"][0]["result"]["error"]["execution_outcome"] == "unknown"


@pytest.mark.parametrize(
    "change,code",
    [
        ("expiry", "SESSION_EXPIRED"),
        ("configuration", "SESSION_CONFIGURATION_CHANGED"),
        ("mutation", "SESSION_CONFIGURATION_CHANGED"),
        ("budget", "SESSION_OPERATION_LIMIT"),
    ],
)
async def test_queued_call_rechecks_authority_and_lifetime(harness, change, code):
    h = harness
    assert (await h.app.invoke("read", {}, session_id=h.sid)).exit_code == 0
    async with h.session.runtimes._lock:
        queued = asyncio.create_task(h.app.invoke("read", {}, session_id=h.sid))
        await anyio.sleep(0)
        assert h.session.active_calls == 1
        if change == "expiry":
            h.clock = h.app.sessions.settings.lifetime_seconds + 1
        elif change == "configuration":
            h.app.workspace.profile.services["api"].base_url = "https://other.invalid"
            h.app.workspace.profile.credentials.bindings["test/token"] = "NEXT"
        elif change == "mutation":
            h.app.workspace.registry.get("read").mutating = True
        else:
            h.app.sessions.settings.max_operations = 1
    rejected = await queued
    assert rejected.error.code == code and rejected.error.execution_outcome == "not_sent"
    assert len(h.requests) == 1 and len(h.builds) == 1
    if change == "expiry":
        assert h.clients[0].closes == 1


async def test_expired_idle_session_releases_clients_and_pools(harness):
    h = harness
    for name in ("read", "query"):
        assert (await h.app.invoke(name, {}, session_id=h.sid)).exit_code == 0
    h.clock = h.app.sessions.settings.idle_seconds
    await h.app.sessions.reap_expired()
    assert (await h.app.invoke("read", {}, session_id=h.sid)).error.code == "SESSION_EXPIRED"
    assert h.clients[0].closes == h.pools[0].closes == 1


@pytest.mark.parametrize("cancel", [True, False])
async def test_failed_composition_is_never_published(harness, monkeypatch, cancel):
    h = harness
    closed = []
    original = HttpxAdapter.aclose

    async def track(self):
        closed.append(self)
        await original(self)

    def fail(*args, **kwargs):
        if cancel:
            raise asyncio.CancelledError()
        raise RuntimeFailure(ExitCode.INVALID_INPUT, "BAD_PLAN", "Synthetic compilation failure")

    monkeypatch.setattr(HttpxAdapter, "aclose", track)
    with monkeypatch.context() as patch:
        patch.setattr(CatalogCompiler, "compile", fail)
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await h.app.invoke("read", {}, session_id=h.sid)
        else:
            assert (await h.app.invoke("read", {}, session_id=h.sid)).error.code == "BAD_PLAN"
    assert len(closed) == 1 and not h.requests
    assert (await h.app.invoke("read", {}, session_id=h.sid)).exit_code == 0
    assert (await h.app.close_session(h.sid)).exit_code == 0
    assert len(closed) == 2 and closed[0] is not closed[1]


async def test_cancel_during_identity_retirement_cannot_dispatch(harness, monkeypatch):
    h = harness
    assert (await h.app.invoke("read", {}, session_id=h.sid)).exit_code == 0
    h.env["TOKEN"] = "synthetic-new"
    original = HttpxAdapter.aclose

    async def retiring(self):
        await original(self)
        h.started.set()
        await h.resume.wait()

    monkeypatch.setattr(HttpxAdapter, "aclose", retiring)
    queued = asyncio.create_task(h.app.invoke("read", {}, session_id=h.sid))
    await h.started.wait()
    queued.cancel()
    h.resume.set()
    with pytest.raises(asyncio.CancelledError):
        await queued
    assert len(h.requests) == 1 and h.clients[0].closes == 1


async def test_custom_factory_keeps_per_call_lifetime(harness, monkeypatch):
    h = harness
    created, closed = [], []

    class Stateful:
        kind = "mutable"

        async def aclose(self):
            closed.append(self)

    class Plugin(ProductPlugin):
        def build_components(self, profile, credentials, redactor):
            created.append(Stateful())
            return ProductComponents(handlers=[created[-1]])

    root = h.app.workspace.path.parent
    manifest = json.loads((root / "agentqit.yaml").read_text())
    (root / "agentqit.yaml").write_text(json.dumps({**manifest, "product": "custom"}))
    plugin = Plugin("custom", root / "operations.yaml")
    monkeypatch.setattr("qa_runtime.workspace.product_plugin_for", lambda _: plugin)
    app = WorkspaceApplication(Workspace.load(root, env=h.env), env=h.env)
    try:
        sid = (await app.open_session()).result["session_id"]
        for _ in range(2):
            assert (await app.invoke("read", {}, session_id=sid)).exit_code == 0
        assert len(created) == 2 and created[0] is not created[1] and created == closed
        assert [client.closes for client in h.clients] == [1, 1]
    finally:
        await app.aclose()


async def test_reaper_defers_cleanup_only_until_active_lease_finishes(harness):
    h = harness
    h.block = True
    first = asyncio.create_task(h.app.invoke("read", {}, session_id=h.sid))
    await h.started.wait()
    h.clock = h.app.sessions.settings.lifetime_seconds + 1
    await h.app.sessions.reap_expired()
    assert h.session.status == "expired" and h.clients[0].closes == 0
    h.resume.set()
    assert (await first).exit_code == 0
    assert h.clients[0].closes == 1


@pytest.mark.parametrize("error", [RuntimeError(), asyncio.CancelledError()])
async def test_failed_close_preserves_other_owners_browser_and_artifacts(harness, monkeypatch, error):
    h = harness
    for name in ("read", "query"):
        assert (await h.app.invoke(name, {}, session_id=h.sid)).exit_code == 0
    original = h.clients[0].aclose
    browser_closed = []

    async def fail_close():
        await original()
        raise error

    async def close_browser():
        browser_closed.append(True)

    monkeypatch.setattr(h.clients[0], "aclose", fail_close)
    h.session.browser = SimpleNamespace(aclose=close_browser)
    closed = await h.app.close_session(h.sid)
    assert closed.status == "partial" and closed.warnings
    await asyncio.gather(h.app.aclose(), h.app.aclose())
    assert browser_closed == [True] and h.session.artifacts._closed
    assert h.clients[0].closes == h.pools[0].closes == 1
