"""QA-only review of a single scoped cancellation session. No execution or retries."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from qa_runtime.contracts import CommandResult, ResultStatus
from qa_runtime.evidence import EvidenceRecord


@dataclass(frozen=True)
class Review:
    verdict: Literal["PASS", "FAIL", "INCONCLUSIVE"]
    gaps: tuple[str, ...] = ()
    attempts: tuple[str, ...] = ()
    requirement: str = "orders-requirements@1.0.0#req-2"


def _records(page: CommandResult, session_id: str) -> list[EvidenceRecord]:
    data = page.result
    if (
        page.command != "session evidence"
        or page.exit_code
        or page.status != ResultStatus.SUCCESS
        or data["session_id"] != session_id
        or data["offset"] != 0
        or data["total"] != len(data["attempts"])
        or data.get("oversized_attempts")
    ):
        raise ValueError
    rows = [EvidenceRecord.model_validate(row) for row in data["attempts"]]
    attempts, runs = set(), set()
    previous = None
    for row in rows:
        result = row.result
        if (
            not result
            or result.status != ResultStatus.SUCCESS
            or result.exit_code
            or result.error
            or row.omitted
            or result.command != "invoke " + row.operation_id
            or result.evidence != [row.attempt_id]
            or row.attempt_id in attempts
            or result.run_id in runs
            or result.finished_at < result.started_at
            or (previous and result.started_at < previous)
        ):
            raise ValueError
        attempts.add(row.attempt_id)
        runs.add(result.run_id)
        previous = result.finished_at
    return rows


def _confirmed(values: list[str]) -> str | None:
    # A contradiction requires two independent, agreeing follow-up observations.
    confirmed, candidate = "CANCELLED", None
    for value in values:
        if confirmed is not None:
            if value != confirmed:
                confirmed = candidate = None
        elif candidate == value:
            confirmed = value
        else:
            candidate = value
    return confirmed if values else None


@dataclass
class _UI:
    navigation: str | None = None
    page_id: str | None = None
    snapshots: set[str] = field(default_factory=set)
    statuses: list[str] = field(default_factory=list)
    screenshot: bool = False

    def refresh(self, page_id: str) -> None:
        if not page_id:
            raise ValueError
        self.navigation = page_id
        self.screenshot = False

    def observe(self, data: dict) -> None:
        snapshot = data["snapshot_id"]
        if not self.navigation or self.navigation != data["page_id"] or not snapshot or snapshot in self.snapshots:
            raise ValueError
        self.snapshots.add(snapshot)
        self.page_id, self.navigation = self.navigation, None
        self.statuses.append(data["status"])

    def capture(self, result: CommandResult, session_id: str) -> None:
        data = result.result
        artifact = data["artifact"]
        if (
            self.navigation
            or not self.page_id
            or data["page_id"] != self.page_id
            or not artifact["id"]
            or artifact["session_id"] != session_id
            or artifact["run_id"] != result.run_id
            or artifact["media_type"] != "image/png"
        ):
            raise ValueError
        self.screenshot = True


def review_cancellation(
    page: CommandResult, *, session_id: str, order_id: str, build: str, require_screenshot: bool = False
) -> Review:
    """Consume the host's complete detail page. Only a fresh read can confirm a write."""
    try:
        rows = _records(page, session_id)
        before = after = receipt = listed = None
        api, ui = [], _UI()
        for row in rows:
            operation = row.operation_id
            data = row.result.result
            if operation == "browser.screenshot":
                ui.capture(row.result, session_id)
                continue
            if data["build"] != build:
                raise ValueError
            if operation == "browser.navigate":
                if receipt is None:
                    raise ValueError
                ui.refresh(data["page_id"])
                continue
            if data["id"] != order_id or data["status"] not in ("CREATED", "CANCELLED"):
                raise ValueError
            if operation in ("orders.get", "orders.cancel") and row.input["order-id"] != order_id:
                raise ValueError
            if operation == "orders.list":
                if not data["inventory"]:
                    raise ValueError
                if receipt is None:
                    if before is not None or data["status"] != "CREATED":
                        raise ValueError
                    before = data["inventory"]
                else:
                    if after is not None:
                        raise ValueError
                    after = data["inventory"]
                    listed = data["status"]
            elif operation == "orders.cancel":
                if receipt is not None:
                    raise ValueError
                receipt = data["status"]
            elif operation == "orders.get":
                if receipt is not None:
                    api.append(data["status"])
            elif operation == "browser.observe":
                ui.observe(data)
            else:
                raise ValueError
    except (KeyError, ValueError, TypeError, AttributeError):
        return Review("INCONCLUSIVE", ("invalid_evidence",))

    attempts = tuple(row.attempt_id for row in rows)
    checks = {
        "inventory_before": before,
        "cancellation": receipt,
        "api": _confirmed(api),
        "inventory_after": after,
        "ui": _confirmed(ui.statuses) if ui.navigation is None else None,
        "screenshot": ui.screenshot or not require_screenshot,
    }
    gaps = tuple(key for key, value in checks.items() if not value)
    if gaps:
        return Review("INCONCLUSIVE", gaps, attempts)
    if before != after or "CREATED" in (checks["api"], checks["ui"]):
        return Review("FAIL", attempts=attempts)
    if "CREATED" in (receipt, listed):
        return Review("INCONCLUSIVE", ("conflicting_status",), attempts)
    return Review("PASS", attempts=attempts)
