"""Scripted decisions and an optional, local JSON model bridge."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from .cases import STEPS, TASKS
from .control import Claim, scripted
from .scoring import MissingEvidence


@dataclass(frozen=True)
class Scripted:
    revision: str = "scripted/v1"

    async def run(self, trace, act):
        async def choose(action):
            with trace.record("model", "choose") as event:
                event.tokens = 0
                event.cost = 0
            return await act(action)

        for action in ("discover", "plan", "invalid"):
            await choose(action)
        task = trace.task
        if task == "ui":
            claim = await scripted(TASKS[task], choose)
        else:
            calls = [await choose(action) for action in STEPS[task]]
            with trace.record("model", "claim") as event:
                event.tokens = 0
                event.cost = 0
                if task == "replay":
                    passed = len(calls[-1][1]["orders"]) == 1 and calls[0][1] == calls[1][1]
                else:
                    passed = [v["status"] for _, v in calls[-2:]] == ["CANCELLED", "CREATED"]
                return Claim("PASS" if passed else "FAIL", tuple(ref for ref, _ in calls))
        with trace.record("model", "claim") as event:
            event.tokens = 0
            event.cost = 0
            return claim


class Decision(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    action: str | None = None
    verdict: Literal["PASS", "FAIL"] | None = None
    refs: list[str] = Field(default_factory=list)
    tokens: int | None = Field(default=None, ge=0)
    cost: float | None = Field(default=None, ge=0)


@dataclass(frozen=True)
class Endpoint:
    url: str
    revision: str

    def __post_init__(self):
        url = httpx.URL(self.url)
        if url.scheme != "http" or url.host not in {"127.0.0.1", "::1"} or url.userinfo or url.query or url.fragment:
            raise ValueError("Use an explicit loopback HTTP endpoint without credentials")
        if not self.revision.strip():
            raise ValueError("Pin the model revision")

    async def request(self, payload):
        async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
            response = await client.post(self.url, json={"revision": self.revision, **payload})
            response.raise_for_status()
            return response.json()

    async def run(self, trace, act):
        history = []
        choices = ["discover", "plan", *dict.fromkeys(STEPS[trace.task])]
        for _ in range(32):
            with trace.record("model", "choose") as event:
                decision = Decision.model_validate(
                    await self.request(
                        {
                            "task": TASKS[trace.task],
                            "choices": choices,
                            "history": history,
                            "seed": trace.seed,
                            "prompt": trace.prompt,
                            "role": trace.agent,
                            **({"token_limit": event.token_limit} if event.token_limit is not None else {}),
                        }
                    )
                )
                event.tokens = decision.tokens
                event.cost = decision.cost
            if decision.verdict and decision.action is None:
                return Claim(decision.verdict, tuple(decision.refs))
            if decision.verdict or decision.action not in choices:
                raise MissingEvidence
            ref, value = await act(decision.action)
            history.append({"action": decision.action, "ref": ref, "value": value})
        return None
