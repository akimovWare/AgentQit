"""Local metadata only. Each outbound call creates exactly one event."""

from __future__ import annotations

import json
import time
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from uuid import uuid4

JOURNALED = {"observe_operation", "invoke_operation", "browser_action", "observe_page", "checkpoint_operation"}


@dataclass
class Event:
    kind: str
    name: str
    start: float
    session: str | None
    call_id: str = field(default_factory=lambda: uuid4().hex)
    duration: float = 0
    status: str = "interrupted"
    run_id: str | None = None
    tokens: int | None = None
    cost: float | None = None
    retries: int = 0
    token_limit: int | None = None


@dataclass
class Trace:
    experiment: str
    task: str
    agent: str
    revision: str
    seed: int | None
    deadline_seconds: float
    trial: str = field(default_factory=lambda: uuid4().hex)
    harness: str = "orders/v1"
    prompt: str = "claims/v1"
    session: str | None = None
    started: float = field(default_factory=time.monotonic)
    events: list[Event] = field(default_factory=list)
    reconciled: int | None = None
    verdict: str | None = None

    @contextmanager
    def record(self, kind, name):
        event = Event(kind, name, time.monotonic() - self.started, self.session)
        self.events.append(event)
        try:
            yield event
            if event.status == "interrupted":
                event.status = "ok"
        finally:
            event.duration = time.monotonic() - self.started - event.start

    @asynccontextmanager
    async def decision(self, name):
        with self.record("model", name) as event:
            yield event

    def reconcile(self, page):
        attempts = [e for e in self.events if e.kind == "tool" and e.name in JOURNALED]
        runs = [e.run_id for e in attempts if e.run_id]
        stored = [(r.get("result") or {}).get("run_id") for r in page["attempts"]]
        matched = (
            page["session_id"] == self.session
            and all(e.session == self.session and (e.run_id or e.status == "rejected") for e in attempts)
            and page["total"] == len(stored)
            and len(set(runs)) == len(runs)
            and Counter(runs) == Counter(stored)
        )
        self.reconciled = len(runs) if matched else None
        return matched


def envelope(response):
    if response.structured_content is not None:
        return response.structured_content
    for item in response.content:
        if item.type == "text":
            try:
                value = json.loads(item.text)
            except ValueError:
                continue
            if isinstance(value, dict) and value.get("schema_version") == "1.0":
                return value
    return None


class TracedClient:
    def __init__(self, client, trace):
        self.client, self.trace = client, trace

    async def call_tool(self, name, arguments, **options):
        with self.trace.record("tool", name) as event:
            result = await self.client.call_tool(name, arguments, **options)
            data = envelope(result)
            if result.is_error:
                event.status = "rejected"
            if data:
                event.run_id = data.get("run_id")
                if name == "open_session" and not result.is_error:
                    self.trace.session = event.session = data["result"]["session_id"]
                if result.structured_content is None:
                    result = result.model_copy(update={"structured_content": data})
            return result
