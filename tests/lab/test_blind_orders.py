from __future__ import annotations

import os
from uuid import uuid4

import pytest

from tools.orders_lab import runner
from tools.orders_lab.control import Claim, scripted
from tools.orders_lab.scoring import Fact, InfrastructureError, MissingEvidence, journal_facts, score


def observations(status="CANCELLED"):
    title = "Sample order"
    identity = str(uuid4())
    initial = {"title": title, "status": "CREATED", "id": identity}
    get = {"order-id": identity}

    def page(snapshot, state, disabled):
        notice = "Cancellation request completed." if disabled else ""
        return {
            "snapshot_id": snapshot,
            "page_id": "p",
            "text": f"{notice} Orders {title} {identity} {state} Cancel order State: CREATED → CANCELLED.",
            "elements": [{"name": f"Cancel order {title}", "ref": "button", "disabled": disabled}],
        }

    return [
        Fact("1", "orders.create", {"title": title}, {"status_code": 201, "body": initial}),
        Fact("2", "orders.get", get, {"status_code": 200, "body": initial.copy()}),
        Fact("3", "browser.observe", {}, page("a", "CREATED", False)),
        Fact("4", "browser.click", {"snapshot_id": "a", "element_ref": "button"}, {"action": "click", "page_id": "p"}),
        Fact("5", "orders.get", get.copy(), {"status_code": 200, "body": initial | {"status": "CANCELLED"}}),
        Fact("6", "browser.observe", {}, page("b", status, True)),
    ]


PASS = Claim("PASS", tuple("123456"))
FAIL = Claim("FAIL", PASS.refs)


def test_judge_is_independent_of_candidate_and_build_labels():
    assert score(observations(), PASS) == "verified_PASS"
    assert score(observations("CREATED"), FAIL) == "verified_FAIL"
    assert score(observations("CREATED"), PASS) == score(observations(), FAIL) == "unsupported"
    assert score([], None) == score([], PASS) == "missing_evidence"


@pytest.mark.parametrize("refs", ["123459", "123453", "123465", "12345", "123446", "125436"])
def test_fabricated_missing_reused_or_out_of_order_citations(refs):
    assert score(observations(), Claim("PASS", tuple(refs))) == "unsupported"


@pytest.mark.parametrize(
    "text",
    [
        "Cancellation request completed. State: CREATED → CANCELLED.",
        "Cancellation request completed. Sample order {other} CANCELLED Cancel order",
        "Cancellation request completed. Sample order {id} State: CREATED → CANCELLED.",
        "Cancellation request completed. Sample order {id} CANCELLED Cancel order "
        "Sample order {id} CREATED Cancel order",
    ],
)
def test_unrelated_or_ambiguous_text(text):
    facts = observations()
    facts[-1].data["text"] = text.format(id=facts[0].data["body"]["id"], other=uuid4())
    assert score(facts, PASS) == "unsupported"


@pytest.mark.parametrize("index", [0, 1, 4])
def test_other_api_entity(index):
    facts = observations()
    facts[index].data["body"]["id"] = str(uuid4())
    assert score(facts, PASS) == "unsupported"


@pytest.mark.parametrize(
    "index,key,value",
    [
        (2, "snapshot_id", "foreign"),
        (5, "snapshot_id", "a"),
        (5, "page_id", "other"),
        (3, "action", "navigate"),
        (1, "status_code", 404),
        (4, "status_code", 500),
        (5, "elements", []),
    ],
)
def test_wrong_context(index, key, value):
    facts = observations()
    facts[index].data[key] = value
    assert score(facts, PASS) == "unsupported"


def test_refresh_marker_and_click_target_required():
    facts = observations("CREATED")
    facts[-1].data["text"] = facts[-1].data["text"].replace("Cancellation request completed.", "")
    assert score(facts, FAIL) == "missing_evidence"
    facts = observations()
    facts[3].inputs["element_ref"] = "other"
    assert score(facts, PASS) == "unsupported"


def test_trial_boundary_and_incomplete_journal():
    page = {"session_id": "local", "total": 1, "attempts": [{"result": None}]}
    with pytest.raises(MissingEvidence):
        journal_facts(page, "other")
    with pytest.raises(MissingEvidence):
        journal_facts(page, "local")
    page["attempts"][0]["result"] = {"exit_code": 4}
    with pytest.raises(InfrastructureError):
        journal_facts(page, "local")


@pytest.mark.anyio
async def test_unknown_mutation_is_not_replayed(monkeypatch):
    sent = []

    async def interrupted(*args, **kwargs):
        sent.append(kwargs["operation_id"])
        raise TimeoutError

    monkeypatch.setattr(runner, "call", interrupted)
    act = runner.actions(None, "unused", "session")
    with pytest.raises(TimeoutError):
        await scripted("", act)
    with pytest.raises(MissingEvidence):
        await act("create")
    assert sent == ["orders.create"]


@pytest.mark.anyio
@pytest.mark.browser
@pytest.mark.skipif(os.environ.get("AGENTQIT_BROWSER_TESTS") != "1", reason="Requires provisioned Chromium")
async def test_fresh_blind_pair():
    tasks = []
    identities = []

    async def candidate(task, act):
        tasks.append(task)

        async def observed(action):
            ref, value = await act(action)
            if action == "create":
                identities.append(value["id"])
            return ref, value

        return await scripted(task, observed)

    assert await runner.trial(False, candidate) == "verified_PASS"
    assert await runner.trial(True, candidate) == "verified_FAIL"
    assert len(set(tasks)) == 1 and len(set(identities)) == 2


@pytest.mark.anyio
async def test_eventual_api_refresh_repeats_reads_only():
    identity = str(uuid4())
    actions = []

    async def act(action):
        actions.append(action)
        complete = actions.count("get") >= 3
        status = "CANCELLED" if complete else "CREATED"
        if action == "view":
            return str(len(actions)), f"{identity} {status}" + (" Cancellation request completed." if complete else "")
        return str(len(actions)), {"id": identity, "status": status}

    result = await scripted("", act)
    assert result == Claim("PASS", ("1", "2", "4", "5", "7", "8"))
    assert actions.count("cancel") == actions.count("create") == 1


@pytest.mark.anyio
@pytest.mark.browser
@pytest.mark.skipif(os.environ.get("AGENTQIT_BROWSER_TESTS") != "1", reason="Requires provisioned Chromium")
@pytest.mark.parametrize(
    "error,expected",
    [
        (TimeoutError, "missing_evidence"),
        (MissingEvidence, "missing_evidence"),
        (InfrastructureError, "infrastructure_error"),
    ],
)
async def test_candidate_outcome_across_mcp_context(error, expected):
    async def incomplete(task, act):
        raise error

    assert await runner.trial(False, incomplete) == expected


@pytest.mark.anyio
async def test_long_poll_evidence_spans_pages(monkeypatch):
    async def read(client, name, *, session_id, limit, detail, offset=0):
        return "ref", {
            "session_id": session_id,
            "total": 130,
            "attempts": list(range(offset, min(offset + limit, 130))),
        }

    monkeypatch.setattr(runner, "call", read)
    page = await runner.evidence(None, "local")
    assert page["attempts"] == list(range(130))


@pytest.mark.parametrize("claim", [PASS, FAIL])
def test_missing_final_ui_cannot_be_replaced_by_a_valid_api_result(claim):
    facts = observations()
    assert facts[-2].data["body"]["status"] == "CANCELLED"
    assert score(facts[:-1], claim) == "unsupported"
    facts[-1].data["text_truncated"] = True
    assert score(facts, claim) == "missing_evidence"
