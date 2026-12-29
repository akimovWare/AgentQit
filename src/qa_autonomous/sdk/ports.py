"""An adapter receives only services appropriate to its role."""

from typing import Protocol

from qa_autonomous.sdk.messages import Action, Reply, Step


class Provider(Protocol):
    async def aclose(self) -> None: ...


class ModelProvider(Provider, Protocol):
    async def decide(self, step: Step) -> Reply: ...


class SourceProvider(Provider, Protocol):
    async def snapshot(self, request: dict) -> dict: ...


class BuildProvider(Provider, Protocol):
    async def verify(self, target: dict) -> dict: ...


class PolicyProvider(Provider, Protocol):
    async def check(self, intent: Action) -> bool: ...


class ToolProvider(Provider, Protocol):
    async def describe(self, operation: str) -> dict: ...
    async def plan(self, action: Action) -> dict: ...
    async def observe(self, action: Action) -> dict: ...


class RunStore(Provider, Protocol):
    async def commit(self, expected_version: int, events: tuple[dict, ...]) -> int: ...


class ArtifactStore(Provider, Protocol):
    async def put(self, key: str, content: bytes) -> None: ...
    async def read(self, key: str) -> bytes: ...


class Evaluator(Provider, Protocol):
    async def evaluate(self, snapshot: dict) -> dict: ...
