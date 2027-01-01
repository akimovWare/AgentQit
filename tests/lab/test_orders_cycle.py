"""Acceptance and fault injection for the single-host prepared cycle."""

import asyncio
import json
import sqlite3
import subprocess
import sys
from collections import Counter

import pytest
from pydantic import ValidationError

from examples.autonomous.orders_cycle import GOAL, PROJECT, prepared, review
from qa_autonomous.adapters.cycles import SQLiteCycles
from qa_autonomous.core.state import after
from qa_autonomous.feature.cycle import drive
from qa_autonomous.feature.cycle_state import Request
from qa_autonomous.feature.workflow import Objection, Review
from qa_autonomous.sdk.messages import canonical, digest
from qa_runtime.errors import RuntimeFailure


class Clock:
    now = "2027-01-01T00:00:00Z"

    def __call__(self):
        return self.now

    def tick(self, seconds=1):
        self.now = after(self.now, seconds)


def request(**kwargs):
    return Request(schema="qa.cycle/v1", project=PROJECT, goal=GOAL, request_id="trial", **kwargs)


def invoke(path, *args, code=0):
    call = subprocess.run(
        [
            sys.executable,
            "-m",
            "examples.autonomous.orders_cycle",
            "--state",
            str(path),
            "--request-id",
            "trial",
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    assert call.returncode == code, call.stderr or call.stdout
    message = json.loads(call.stdout)
    assert message["schema_version"] == "1.0" and message["exit_code"] == code
    return message["result"] if not code else message["error"]


def test_process_handoff_and_idempotent_command(tmp_path):
    path = tmp_path / "runs.db"
    assert invoke(path, "--goal", "other", code=7)["code"] == "UNSUPPORTED_GOAL"
    assert not path.exists()
    first = invoke(path, "--steps", "1")
    assert first["status"] == "READY" and first["usage"]["reads"] == 1
    done = invoke(path)
    assert done == invoke(path)
    assert done["run_id"] == first["run_id"] and done["usage"]["reads"] == 3
    assert done["verdict"] == "PASS"
    assert invoke(path, "--case", "defect", code=7)["code"] == "REQUEST_CONFLICT"
    bundle = invoke(path, "--report")
    assert bundle["report"]["run_id"] == first["run_id"]
    assert len({s["operation"] for s in bundle["report"]["journal"]}) == 3


@pytest.mark.parametrize(
    ("case", "status", "verdict", "reads"),
    [("pass", "COMPLETED", "PASS", 3), ("defect", "COMPLETED", "FAIL", 6), ("missing", "BLOCKED", "INCONCLUSIVE", 3)],
)
def test_prepared_outcomes_and_immutable_bundle(tmp_path, case, status, verdict, reads):
    clock = Clock()
    store = SQLiteCycles(tmp_path / "runs.db", clock=clock)
    orders = prepared(case)
    run = asyncio.run(drive(store, request(), orders.profile, orders.read, review))
    assert run.status == status and run.reads == reads
    clock.tick(1000)
    assert asyncio.run(drive(store, request(), orders.profile, orders.read, review)) == run
    result = asyncio.run(store.report(PROJECT, "trial"))
    doc, md = result["report"], result["markdown"]
    assert doc == run.snapshot() and doc["verdict"] == doc["audit"]["verdict"] == verdict
    assert f"{status} / {verdict}" in md
    assert result["manifest"]["snapshot"] == digest(doc) and digest(doc) in md
    assert doc["usage"]["model_calls"] == doc["usage"]["tokens"] == 0
    assert json.dumps(doc["usage"], sort_keys=True) in md
    for entry in doc["journal"]:
        assert all(value in md for value in entry.values())
    assert not any(a["operation"] == "orders.cancel" for a in doc["journal"])
    if case == "defect":
        assert "expected=CANCELLED" in md and "observed=CREATED, CREATED" in md
    if case == "missing":
        assert run.reviews == 0 and "browser.observe UI_UNAVAILABLE" in md and doc["audit"]["gaps"]
        assert "browser.observe expected=CANCELLED" in md


def test_wait_cancel_and_limits(tmp_path):
    orders, clock = prepared("pass"), Clock()
    store = SQLiteCycles(tmp_path / "cycle.db", clock=clock)

    def run(req, **kwargs):
        return asyncio.run(drive(store, req, orders.profile, orders.read, review, **kwargs))

    waiting = run(request(), ready=False)
    assert waiting.status == "WAITING" and not waiting.actions
    assert waiting == run(request(), ready=False)
    with pytest.raises(RuntimeFailure) as exc:
        run(request(max_reads=1))
    assert exc.value.code == "REQUEST_CONFLICT"
    cancelled = run(request(), cancel=True)
    assert cancelled == run(request()) and cancelled.snapshot()["verdict"] == "INCONCLUSIVE"
    req = request(max_reads=2).model_copy(update={"request_id": "limited"})
    assert run(req, steps=1).reads == 1
    stopped = run(req)
    assert stopped.reason == "READ_LIMIT" and stopped.reads == 2
    req = request(seconds=5).model_copy(update={"request_id": "timed"})
    assert run(req, ready=False).status == "WAITING"
    clock.tick(5)
    assert run(req).reason == "DEADLINE"
    with pytest.raises(ValidationError):
        Request.model_validate_json(canonical({**req.model_dump(mode="json"), "permissions": "write"}))


def test_crash_and_late_worker_cannot_replace_new_claim(tmp_path):
    path = tmp_path / "runs.db"
    clock, orders = Clock(), prepared("pass")

    async def scenario():
        store = SQLiteCycles(path, clock=clock)
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(ticket):
            entered.set()
            await release.wait()
            return await orders.read(ticket)

        first = await drive(store, request(), orders.profile, orders.read, review, steps=1)
        old = asyncio.create_task(drive(store, request(), orders.profile, slow, review))
        await asyncio.wait_for(entered.wait(), 5)
        other = SQLiteCycles(path, clock=clock)
        busy = await drive(other, request(), orders.profile, orders.read, review)
        assert busy.pending and busy.reads == 3
        with pytest.raises(RuntimeFailure) as stale:
            await store.save(first, at=clock(), reason="LOST")
        assert stale.value.code == "STALE_WRITER"
        clock.tick(30)
        replacement = await drive(other, request(), orders.profile, orders.read, review, steps=1)
        assert replacement.actions[1].outcome == "EXPIRED" and replacement.reads == 4
        assert replacement.samples[0] == first.samples[0]
        assert replacement.actions[2].check == busy.pending.check
        release.set()
        with pytest.raises(RuntimeFailure) as late:
            await old
        assert late.value.code == "STALE_RESPONSE"
        assert await other.start(first) == replacement
        done = await drive(other, request(), orders.profile, orders.read, review)
        assert done.reads == 5 and done.snapshot()["verdict"] == "PASS"

    asyncio.run(scenario())


def test_objection_rechecks_only_one_verified_read(tmp_path):
    clock, orders = Clock(), prepared("pass")
    store = SQLiteCycles(tmp_path / "runs.db", clock=clock)
    screens = []

    async def challenge(screen):
        screens.append(screen)
        row = screen.checks[1]
        return Review(
            snapshot=digest(screen),
            decision=Objection(
                check=row.target.check, ref=row.evidence.refs[0], reason="Check this API response again"
            ),
        )

    paused = asyncio.run(drive(store, request(), orders.profile, orders.read, challenge))
    assert paused.reason == "FRESH_READ_REQUIRED" and len(screens) == 1
    assert paused.actions[-1].snapshot == digest(screens[0])
    assert {s.reading().evidence for s in paused.samples} == {r.evidence.refs[0] for r in screens[0].checks}
    clock.tick()
    done = asyncio.run(drive(store, request(), orders.profile, orders.read, review))
    assert done.snapshot()["verdict"] == "PASS" and done.reviews == 2
    assert Counter(s.ticket.binding.operation for s in done.samples) == {
        "orders.list": 1,
        "orders.get": 2,
        "browser.observe": 1,
    }
    assert done.samples[-1].ticket.attempt != done.samples[1].ticket.attempt
    assert done.flow.audit.retired == (screens[0].checks[1].evidence.refs[0],)


@pytest.mark.parametrize("fault", ["expired", "wrong_reference", "wrong_snapshot"])
def test_invalid_review_never_approves(tmp_path, fault):
    clock, orders = Clock(), prepared("pass")
    store = SQLiteCycles(tmp_path / "runs.db", clock=clock)

    async def short(ticket):
        sample = await orders.read(ticket)
        return sample.model_copy(update={"valid_until": after(clock(), 2)})

    async def broken(screen):
        if fault == "expired":
            clock.tick(2)
            return await review(screen)
        if fault == "wrong_snapshot":
            return Review(snapshot=digest("other"), decision="approve")
        return Review(
            snapshot=digest(screen),
            decision=Objection(
                check=screen.checks[0].target.check, ref=screen.checks[1].evidence.refs[0], reason="Other observation"
            ),
        )

    run = asyncio.run(drive(store, request(), orders.profile, short, broken))
    assert run.status == "BLOCKED" and run.reason == "REVIEW_REJECTED"
    assert not run.flow.approved and not run.flow.audit.challenges
    assert run.snapshot()["verdict"] == "INCONCLUSIVE"


def test_expired_before_review_and_replayed_ticket(tmp_path):
    clock, orders = Clock(), prepared("pass")
    store = SQLiteCycles(tmp_path / "runs.db", clock=clock)
    first = asyncio.run(drive(store, request(), orders.profile, orders.read, review, steps=3))
    assert first.reads == 3 and not first.reviews
    clock.tick(300)
    run = asyncio.run(drive(store, request(), orders.profile, orders.read, review))
    assert run.reason == "STALE_EVIDENCE" and not run.reviews

    async def replay(ticket):
        return first.samples[0]

    req = request().model_copy(update={"request_id": "next"})
    with pytest.raises(RuntimeFailure) as exc:
        asyncio.run(drive(store, req, orders.profile, replay, review))
    assert exc.value.code == "STALE_RESPONSE"
    busy = asyncio.run(drive(store, req, orders.profile, orders.read, review))
    assert busy.pending and not busy.flow.audit.facts


def test_report_rejects_corruption(tmp_path):
    path = tmp_path / "runs.db"
    store, orders = SQLiteCycles(path), prepared("pass")
    run = asyncio.run(drive(store, request(), orders.profile, orders.read, review))
    with sqlite3.connect(path) as db:
        db.execute("UPDATE reports SET markdown=?", (b"FAIL",))
    with pytest.raises(RuntimeFailure) as exc:
        asyncio.run(store.report(PROJECT, "trial"))
    assert exc.value.code == "INCONSISTENT_REPORT"
    with sqlite3.connect(path) as db:
        db.execute("UPDATE cycle_log SET state=? WHERE position=?", (b"{}", run.version))
    with pytest.raises(RuntimeFailure) as exc:
        asyncio.run(store.report(PROJECT, "trial"))
    assert exc.value.code == "CORRUPT_STATE"


def test_cancel_during_read_fences_response_even_before_timeout(tmp_path):
    clock, orders = Clock(), prepared("pass")
    store = SQLiteCycles(tmp_path / "runs.db", clock=clock)

    async def cancel_then_return(ticket):
        await drive(store, request(), orders.profile, orders.read, review, cancel=True)
        return await orders.read(ticket)

    with pytest.raises(RuntimeFailure) as exc:
        asyncio.run(drive(store, request(), orders.profile, cancel_then_return, review))
    assert exc.value.code == "STALE_WRITER"
    stopped = asyncio.run(drive(store, request(), orders.profile, orders.read, review))
    assert stopped.status == "CANCELLED" and stopped.actions[-1].outcome == "USER_CANCELLED"
    assert not stopped.samples and not stopped.flow.audit.facts


def test_confirmation_and_review_limits_cannot_be_bypassed(tmp_path):
    clock, orders = Clock(), prepared("defect")
    store = SQLiteCycles(tmp_path / "runs.db", clock=clock)
    one = asyncio.run(drive(store, request(max_reads=3), orders.profile, orders.read, review))
    assert one.reads == 3 and one.snapshot()["verdict"] == "INCONCLUSIVE"
    assert one.actions[-1].outcome == "READ_LIMIT"

    async def challenge(screen):
        row = screen.checks[0]
        return Review(
            snapshot=digest(screen),
            decision=Objection(check=row.target.check, ref=row.evidence.refs[0], reason="Confirm inventory"),
        )

    orders = prepared("pass")
    req = request(max_reviews=1).model_copy(update={"request_id": "limited-review"})
    waiting = asyncio.run(drive(store, req, orders.profile, orders.read, challenge))
    assert waiting.status == "WAITING"
    clock.tick()
    limited = asyncio.run(drive(store, req, orders.profile, orders.read, review))
    assert limited.reason == "REVIEW_LIMIT" and limited.snapshot()["verdict"] == "INCONCLUSIVE"


def test_review_rechecks_the_stored_receipts(tmp_path):
    store, orders = SQLiteCycles(tmp_path / "runs.db"), prepared("pass")
    run = asyncio.run(drive(store, request(), orders.profile, orders.read, review, steps=3))
    with pytest.raises(RuntimeFailure) as exc:
        asyncio.run(store.save(run, samples=run.samples[:-1]))
    assert exc.value.code == "CORRUPT_EVIDENCE"
    assert asyncio.run(store.start(run)) == run


def test_wait_resumes_and_a_later_gap_preserves_failure(tmp_path):
    store, orders = SQLiteCycles(tmp_path / "runs.db"), prepared("missing")

    async def wrong_api(ticket):
        sample = await orders.read(ticket)
        if ticket.binding.operation == "orders.get":
            return sample.model_copy(update={"value": "CREATED"})
        return sample

    waiting = asyncio.run(drive(store, request(), orders.profile, wrong_api, review, ready=False))
    finished = asyncio.run(drive(store, request(), orders.profile, wrong_api, review))
    assert finished.run_id == waiting.run_id
    assert finished.status == "BLOCKED" and finished.snapshot()["verdict"] == "FAIL"
    assert finished.flow.audit.gaps[0].reason == "UI_UNAVAILABLE"
