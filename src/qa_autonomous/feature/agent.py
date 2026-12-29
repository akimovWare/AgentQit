"""One source-to-evidence loop shared by embedded runners and service workers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace

from qa_autonomous.feature.catalog import Inventory
from qa_autonomous.feature.design import design
from qa_autonomous.feature.runner import Executor, Result, select_cases
from qa_autonomous.sdk.design import Design, Designer, Feature, Gap
from qa_autonomous.sdk.messages import Message, digest, rejected


@dataclass(frozen=True)
class Prepared:
    feature: Feature
    design: Design
    inventory: Inventory
    _approved_stamp: str | None = field(default=None, repr=False, compare=False, kw_only=True)

    @property
    def gaps(self) -> tuple[Gap, ...]:
        return self.design.gaps + self.inventory.gaps

    @property
    def stamp(self) -> str:
        parts = [
            self.feature.ref,
            self.design.ref,
            [digest(op) for op in self.inventory.generated],
            [digest(binding) for binding in self.inventory.available],
        ]
        if self.inventory.gaps:
            parts.append([digest(gap) for gap in self.inventory.gaps])
        return digest(parts)

    def require_approved(self) -> None:
        if self.stamp != self._approved_stamp:
            raise rejected("PREPARED_TASK_CHANGED")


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
        task = Prepared(feature, proposal, await self.inventory(proposal))
        return replace(task, _approved_stamp=task.stamp)

    async def execute(
        self, run: str, task: Prepared, *, observe: tuple[str, ...] | None = None, pins: Mapping[str, str] | None = None
    ) -> Assessment:
        """A selected follow-up is observation only, even when the executor has write transitions."""
        task.require_approved()
        if task.gaps and observe is None:
            return Assessment(design=task.design, gaps=task.gaps, result=None)
        select_cases(task.feature, task.design, task.inventory, observe, pins=pins)
        fresh = await self.snapshot(task.feature.key)
        if fresh.ref != task.feature.ref:
            raise rejected("SOURCE_MOVED")
        current = replace(task, feature=fresh, inventory=await self.inventory(task.design))
        if current.gaps != task.gaps or current.stamp != task._approved_stamp:
            raise rejected("INVENTORY_MOVED")
        async with self.execution(current) as executor:
            if executor.inventory != current.inventory:
                raise rejected("INVENTORY_MOVED")
            if pins is not None:
                result = await executor.run(run, fresh, current.design, observe=observe, pins=pins)
            elif observe is None:
                result = await executor.run(run, fresh, current.design)
            else:
                result = await executor.run(run, fresh, current.design, observe=observe)
        return Assessment(design=task.design, gaps=current.gaps, result=result)

    async def run(self, key: str, run: str, *, pins: Mapping[str, str] | None = None) -> Assessment:
        return await self.execute(run, await self.inspect(key), pins=pins)
