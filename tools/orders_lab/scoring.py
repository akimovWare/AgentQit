"""Judge only the runner's ordered journal for a single fresh trial."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from .control import Claim


@dataclass(frozen=True)
class Fact:
    ref: str
    operation: str
    inputs: dict[str, Any]
    data: dict[str, Any]


class MissingEvidence(Exception):
    pass


class InfrastructureError(Exception):
    pass


def journal_facts(page: dict, session: str) -> list[Fact]:
    if page["session_id"] != session or page["total"] != len(page["attempts"]) or page.get("oversized_attempts"):
        raise MissingEvidence
    facts = []
    for record in page["attempts"]:
        result = record.get("result")
        if not result or record.get("omitted"):
            raise MissingEvidence
        if result["exit_code"] != 0:
            raise InfrastructureError
        facts.append(Fact(result["run_id"], record["operation_id"], record["input"], result["result"]))
    return facts


def cited(facts: list[Fact], claim: Claim, operations: tuple[str, ...]) -> list[Fact]:
    if not claim.refs or not facts:
        raise MissingEvidence
    by_id = {fact.ref: i for i, fact in enumerate(facts)}
    indices = [by_id[ref] for ref in claim.refs]
    if len(by_id) != len(facts) or sorted(set(indices)) != indices:
        raise ValueError
    chosen = [facts[i] for i in indices]
    if tuple(fact.operation for fact in chosen) != operations:
        raise ValueError
    return chosen


def order(fact: Fact, code: int, title: str) -> dict:
    body = fact.data["body"]
    if fact.data["status_code"] != code or body["title"] != title or str(UUID(body["id"])) != body["id"]:
        raise ValueError
    return body


def _row(view: Fact, title: str, identity: str, *, after: bool) -> str:
    data = view.data
    if data.get("text_truncated") or data.get("elements_truncated"):
        raise MissingEvidence
    if after and "Cancellation request completed." not in data["text"]:
        raise MissingEvidence
    pattern = rf"(?<!\S){re.escape(title)}\s+{identity}\s+(CREATED|CANCELLED)\s+Cancel order\b"
    statuses = re.findall(pattern, data["text"])
    buttons = [item for item in data["elements"] if item["name"] == f"Cancel order {title}"]
    if len(statuses) != 1 or len(buttons) != 1 or buttons[0]["disabled"] is not after:
        raise ValueError
    return statuses[0]


def cancellation(facts: list[Fact], claim: Claim) -> str:
    operations = ("orders.create", "orders.get", "browser.observe", "browser.click", "orders.get", "browser.observe")
    created, before, view, click, after, refreshed = cited(facts, claim, operations)
    if sum(f.operation in {"orders.create", "browser.click", "orders.cancel"} for f in facts) != 2:
        raise ValueError
    title = created.inputs["title"]
    initial = order(created, 201, title)
    identity = initial["id"]
    if initial["status"] != "CREATED" or order(before, 200, title) != initial:
        raise ValueError
    if any(item.inputs["order-id"] != identity for item in (before, after)):
        raise ValueError
    if _row(view, title, identity, after=False) != "CREATED":
        raise ValueError
    if click.inputs["snapshot_id"] != view.data["snapshot_id"] or click.data["action"] != "click":
        raise ValueError
    target = next(item for item in view.data["elements"] if item["name"] == f"Cancel order {title}")
    if click.inputs["element_ref"] != target["ref"] or refreshed.data["snapshot_id"] == view.data["snapshot_id"]:
        raise ValueError
    if view.data["page_id"] != click.data["page_id"] or refreshed.data["page_id"] != view.data["page_id"]:
        raise ValueError
    if order(after, 200, title) != initial | {"status": "CANCELLED"}:
        raise ValueError
    return "PASS" if _row(refreshed, title, identity, after=True) == "CANCELLED" else "FAIL"


def score(facts: list[Fact], claim: Claim | None, judge=cancellation) -> str:
    if claim is None:
        return "missing_evidence"
    try:
        observed = judge(facts, claim)
    except MissingEvidence:
        return "missing_evidence"
    except (KeyError, TypeError, ValueError, StopIteration, AttributeError):
        return "unsupported"
    return f"verified_{observed}" if claim.verdict == observed else "unsupported"
