"""Framed transport for a single model decision. Only the host selects the connection."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Protocol

from pydantic import ValidationError

from qa_autonomous.sdk.messages import Reply, Step, canonical, rejected, utc_now


class Channel(Protocol):
    async def exchange(self, frame: bytes) -> bytes: ...
    async def aclose(self) -> None: ...


class BridgeModel:
    def __init__(self, channel: Channel, *, timeout: float = 40, clock: Callable[[], str] = utc_now):
        self.channel = channel
        self.timeout = timeout
        self.clock = clock

    async def decide(self, step: Step) -> Reply:
        if self.clock() >= step.deadline_at:
            raise rejected("STALE_DECISION")
        async with asyncio.timeout(self.timeout):
            raw = await self.channel.exchange(canonical(step))
        if len(raw) > 65536:
            raise rejected("REPLY_TOO_LARGE")
        try:
            reply = Reply.model_validate_json(raw)
        except ValidationError:
            raise rejected("INVALID_REPLY") from None
        # Do not repair correlation IDs using the request.
        reply.verify(step, self.clock())
        return reply

    async def aclose(self) -> None:
        await self.channel.aclose()


class LocalProcess:
    """One trusted, host-installed process. No inherited environment or arbitrary shell."""

    def __init__(self, process: asyncio.subprocess.Process):
        self.process = process
        self.lock = asyncio.Lock()

    @classmethod
    async def start(cls, executable: str, *args: str) -> LocalProcess:
        from pathlib import Path

        if not Path(executable).is_absolute():
            raise rejected("ABSOLUTE_PATH_REQUIRED")
        process = await asyncio.create_subprocess_exec(
            executable,
            *args,
            env={},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=65536,
        )
        return cls(process)

    async def exchange(self, frame: bytes) -> bytes:
        async with self.lock:
            if not self.process.stdin or not self.process.stdout or self.process.returncode is not None:
                raise rejected("BRIDGE_CLOSED")
            self.process.stdin.write(frame + b"\n")
            await self.process.stdin.drain()
            return await self.process.stdout.readuntil(b"\n")

    async def aclose(self) -> None:
        if self.process.stdin:
            self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(), timeout=2)
        except TimeoutError:
            self.process.kill()
            await self.process.wait()
