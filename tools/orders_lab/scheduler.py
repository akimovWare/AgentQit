"""Team admission and write recovery on one asyncio event loop."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field

from .events import Trace, TracedClient, envelope
from .runner import TITLE, call
from .scoring import MissingEvidence


class Leases:
    """One writer for the complete case, including both orders in the target test."""

    def __init__(self, parallel: int):
        self.slots = asyncio.Semaphore(parallel)
        self.owners = defaultdict(asyncio.Lock)

    @asynccontextmanager
    async def hold(self, entity, seconds):
        async with self.owners[entity], self.slots, asyncio.timeout(seconds):
            yield


class Stopped(MissingEvidence):
    pass


@dataclass
class Meter:
    deadline: float | None
    calls: int | None
    tools: int | None
    tokens: int | None
    per_request: int
    stopped: str | None = None
    charged_tokens: int = 0
    pending: int = 0
    settled: asyncio.Event = field(default_factory=asyncio.Event)

    async def wait_for_credit(self):
        # Zero available tokens may mean another decision is still in flight.
        # Wake all waiters to recheck the balance before synchronous admission.
        while self.tokens == 0 and self.pending and not self.stopped:
            self.settled.clear()
            await self.settled.wait()

    def admit(self, kind, name, remote):
        # Synchronous reservation across workers before the first await. A
        # session always has enough credit to close, including on cancellation.
        if name == "close_session":
            return None
        units = 2 if name == "open_session" else 1
        tool = kind in {"tool", "judge"}
        if self.stopped:
            raise Stopped
        if self.deadline is not None and asyncio.get_running_loop().time() >= self.deadline:
            self.stopped = "deadline"
        elif self.calls is not None and self.calls < units:
            self.stopped = "calls"
        elif tool and self.tools is not None and self.tools < units:
            self.stopped = "tools"
        elif not tool and remote and self.tokens == 0:
            self.stopped = "tokens"
        if self.stopped:
            raise Stopped
        if self.calls is not None:
            self.calls -= units
        if tool and self.tools is not None:
            self.tools -= units
        if tool or not remote:
            return None
        reserved = self.per_request
        if self.tokens is not None:
            reserved = min(reserved, self.tokens)
            self.tokens -= reserved
        self.pending += reserved
        return reserved

    def settle(self, event):
        reserved = event.token_limit
        if reserved is None:
            return
        self.pending -= reserved
        self.settled.set()
        charged = event.tokens if event.tokens is not None else reserved
        self.charged_tokens += charged
        if charged > reserved:
            self.stopped = "bridge_overrun"
            raise Stopped
        if self.tokens is not None:
            self.tokens += reserved - charged


@dataclass(kw_only=True)
class TeamTrace(Trace):
    meter: Meter
    remote: bool
    recovery: str | None = None

    @asynccontextmanager
    async def decision(self, name):
        if self.remote:
            await self.meter.wait_for_credit()
        async with super().decision(name) as event:
            yield event

    @contextmanager
    def record(self, kind, name):
        limit = self.meter.admit(kind, name, self.remote)
        with super().record(kind, name) as event:
            event.token_limit = limit
            try:
                yield event
            finally:
                self.meter.settle(event)


class GuardedClient(TracedClient):
    """Fence the whole session on an ambiguous mutation. Only read back state."""

    async def call_tool(self, name, arguments, **options):
        mutation = name == "invoke_operation" or (
            name == "browser_action" and arguments["command"]["action"] == "click"
        )
        if not mutation:
            return await super().call_tool(name, arguments, **options)
        if self.trace.recovery:
            raise MissingEvidence
        try:
            result = await super().call_tool(name, arguments, **options)
        except Stopped:
            raise
        except asyncio.CancelledError:
            self.trace.recovery = "unresolved"
            raise
        except Exception:
            # The request may already have reached the local server.
            pass
        else:
            data = envelope(result)
            if data and (data.get("error") or {}).get("execution_outcome") != "unknown":
                return result
        self.trace.recovery = "unresolved"
        _, listing = await call(
            self, "observe_operation", session_id=arguments["session_id"], operation_id="orders.list", inputs={}
        )
        if listing["status_code"] == 200:
            rows = listing["body"]["orders"]
            inputs = arguments.get("inputs", {})
            if arguments.get("operation_id") == "orders.create":
                # A pre-existing order cannot confirm an ambiguous same-key replay.
                prior = sum(e.name == "invoke_operation" for e in self.trace.events) - 1
                observed = len(rows) > prior and any(row["title"] == inputs["title"] for row in rows)
            else:
                observed = any(
                    (row["id"] == inputs["order-id"] if "order-id" in inputs else row["title"] == TITLE)
                    and row["status"] == "CANCELLED"
                    for row in rows
                )
            if observed:
                self.trace.recovery = "effect_observed"
        # A read-back cannot substitute for the original run ID.
        raise MissingEvidence
