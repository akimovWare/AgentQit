"""One source-to-evidence loop shared by embedded runners and service workers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from qa_autonomous.feature.catalog import Inventory
from qa_autonomous.feature.design import design, review
from qa_autonomous.feature.runner import Executor, Result
from qa_autonomous.sdk.design import Design, Designer, Feature, Gap
from qa_autonomous.sdk.messages import Message, digest, rejected


@dataclass(frozen=True)
class Prepared:
    feature: Feature
    design: Design
    inventory: Inventory

    @property
    def gaps(self) -> tuple[Gap, ...]:
        return self.design.gaps + self.inventory.gaps

    @property
    def stamp(self) -> str:
        return digest(
            [
                self.feature.ref,
                self.design.ref,
                [digest(op) for op in self.inventory.generated],
                [digest(binding) for binding in self.inventory.available],
            ]
        )


class Assessment(Message):
    design: Design
    gaps: tuple[Gap, ...]
    result: Result | None


@dataclass(frozen=True)
class FeatureAgent:
    """The host supplies the readers and the executor factory. The model sees only the design inputs."""

    snapshot: Callable[[str], Awaitable[Feature]]
    designer: Designer
    inventory: Callable[[Design], Awaitable[Inventory]]
    execution: Callable[[Prepared], AbstractAsyncContextManager[Executor]]
    timeout: int = 120

    async def inspect(self, key: str) -> Prepared:
        feature = await self.snapshot(key)
        if key != feature.key:
            raise rejected("SOURCE_SCOPE")
        proposal = await design(feature, self.designer, timeout=self.timeout)
        return Prepared(feature, proposal, await self.inventory(proposal))

    async def execute(self, run: str, task: Prepared, *, observe: tuple[str, ...] | None = None) -> Assessment:
        """A selected follow-up is observation only, even when the executor has write transitions."""
        if task.design.gaps or (task.inventory.gaps and observe is None):
            return Assessment(design=task.design, gaps=task.gaps, result=None)
        if task.design.feature_ref != task.feature.ref or review(
            task.feature, task.design.analysis, task.design.proposal
        ):
            raise rejected("INCOMPLETE_DESIGN")
        fresh = await self.snapshot(task.feature.key)
        if fresh.ref != task.feature.ref:
            raise rejected("SOURCE_MOVED")
        current = Prepared(fresh, task.design, await self.inventory(task.design))
        if current.gaps != task.gaps or current.stamp != task.stamp:
            raise rejected("INVENTORY_MOVED")
        async with self.execution(current) as executor:
            if executor.inventory != current.inventory:
                raise rejected("INVENTORY_MOVED")
            if observe is None:
                result = await executor.run(run, fresh, current.design)
            else:
                result = await executor.run(run, fresh, current.design, observe=observe)
        return Assessment(design=task.design, gaps=current.gaps, result=result)

    async def run(self, key: str, run: str) -> Assessment:
        return await self.execute(run, await self.inspect(key))
