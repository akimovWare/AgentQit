"""Public task and scripted candidate. Receives only a narrow observation channel."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Claim:
    verdict: str
    refs: tuple[str, ...]


TASK = (
    "Create one order. Confirm CREATED via API and UI. Cancel once in the UI. "
    "After refresh the same order must be CANCELLED via API and UI. "
    "Report PASS or FAIL with the create, initial API and page, click, final API and page references."
)


async def wait_for_row(act, identity, *, after=False):
    async with asyncio.timeout(10):
        while True:
            ref, page = await act("view")
            row = re.search(rf"\b{identity}\s+(CREATED|CANCELLED)\b", page)
            if row and (not after or "Cancellation request completed." in page):
                return ref, row[1]
            await asyncio.sleep(0.1)


async def scripted(task, act):
    created, body = await act("create")
    identity = body["id"]
    before, initial = await act("get")
    await act("open")
    view, status = await wait_for_row(act, identity)
    if initial != body or status != "CREATED" or initial["status"] != status:
        return None
    click, _ = await act("cancel")
    async with asyncio.timeout(10):
        while True:
            final, updated = await act("get")
            if updated["id"] != identity:
                return None
            if updated["status"] == "CANCELLED":
                break
            await asyncio.sleep(0.1)
    ref, status = await wait_for_row(act, identity, after=True)
    return Claim("PASS" if status == "CANCELLED" else "FAIL", (created, before, view, click, final, ref))
