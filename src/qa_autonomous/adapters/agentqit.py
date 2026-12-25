"""Read-only clients. Real input values stay inside the trusted tool host."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from qa_autonomous.sdk.messages import Action, canonical, digest, rejected
from qa_runtime.api import AgentQit, CommandResult


@dataclass(frozen=True)
class Binding:
    """One approved mapping from a model reference to a fully resolved input."""

    action: Action
    definition_hash: str
    input_hash: str


def _success(result: CommandResult) -> dict:
    if result.exit_code or result.status != "success" or result.error or not isinstance(result.result, dict):
        raise rejected("TOOL_UNAVAILABLE")
    return result.result


def _match(record: dict, result: CommandResult, operation: str, inputs: dict) -> str:
    matched = [
        row
        for row in record["attempts"]
        if row.get("operation_id") == operation and (row.get("result") or {}).get("run_id") == result.run_id
    ]
    if len(matched) != 1:
        raise rejected("EVIDENCE_MISMATCH")
    row = matched[0]
    if (
        row.get("omitted")
        or row.get("record_not_inlined")
        or row.get("input") != inputs
        or row.get("requested_input", inputs) != inputs
        or canonical(row["result"].get("result")) != canonical(result.result)
    ):
        raise rejected("EVIDENCE_INCOMPLETE")
    return row["attempt_id"]


class Reader:
    def __init__(self, bindings: tuple[Binding, ...], resolve: Callable[[Action], dict]):
        self.bindings = bindings
        self.resolve = resolve
        self.prepared: set[str] = set()
        self.spent: set[str] = set()

    def _binding(self, action: Action) -> tuple[Binding, dict]:
        matches = [b for b in self.bindings if b.action == action]
        if len(matches) != 1:
            raise rejected("ACTION_OUT_OF_SCOPE")
        inputs = self.resolve(action)
        if digest(inputs) != matches[0].input_hash:
            raise rejected("INPUT_CHANGED")
        return matches[0], inputs

    async def describe(self, operation: str) -> dict:
        raise NotImplementedError

    async def _compile(self, op: str, params: dict) -> CommandResult:
        raise NotImplementedError

    async def _observe(self, op: str, params: dict) -> tuple[str, CommandResult, dict]:
        raise NotImplementedError

    async def plan(self, action: Action) -> dict:
        binding, inputs = self._binding(action)
        info = await self.describe(action.operation)
        if (
            info.get("id") != action.operation
            or info.get("mutating") is not False
            or info.get("kind") != "http"
            or info.get("config", {}).get("method") != "GET"
            or binding.definition_hash != digest(info)
        ):
            raise rejected("CATALOG_MISMATCH")
        result = await self._compile(action.operation, inputs)
        data = _success(result)
        if (
            result.environment != "qa"
            or data.get("operation") != action.operation
            or data.get("input") != inputs
            or data.get("mutating") is not False
            or data.get("network_checked") is not False
        ):
            raise rejected("PLAN_MISMATCH")
        self.prepared.add(digest(action))
        return {"operation": action.operation, "definition_hash": binding.definition_hash, "network_checked": False}

    async def observe(self, action: Action) -> dict:
        _, inputs = self._binding(action)
        key = digest(action)
        if key not in self.prepared or key in self.spent:
            raise rejected("READ_NOT_PREPARED")
        self.spent.add(key)
        session, result, page = await self._observe(action.operation, inputs)
        data = _success(result)
        if result.environment != "qa" or result.warnings or data.get("projection_error"):
            raise rejected("INCOMPLETE_OBSERVATION")
        return {
            "session_id": session,
            "operation_run_id": result.run_id,
            "evidence_attempt_id": _match(page, result, action.operation, inputs),
            "trace_id": result.correlation.trace_id if result.correlation else None,
            "status_code": data["status_code"],
            "body": data["body"],
        }

    async def aclose(self) -> None:
        self.prepared.clear()


class PythonReader(Reader):
    """The host owns the entered AgentQit workspace. Each read owns one fresh session."""

    def __init__(self, client: AgentQit, bindings: tuple[Binding, ...], resolve: Callable[[Action], dict]):
        super().__init__(bindings, resolve)
        self.client = client

    async def describe(self, operation: str) -> dict:
        return (await self.client.describe(operation)).model_dump(mode="json", by_alias=True)

    async def _compile(self, op: str, params: dict) -> CommandResult:
        return await self.client.plan(op, params)

    async def _observe(self, op: str, params: dict) -> tuple[str, CommandResult, dict]:
        async with self.client.session() as session:
            result = await session.observe(op, params)
            page = _success(await session.evidence(detail=True))
            return session.id, result, page


class MCPReader(Reader):
    """The caller supplies an authenticated, already connected MCP client."""

    def __init__(self, client: Any, bindings: tuple[Binding, ...], resolve: Callable[[Action], dict]):
        super().__init__(bindings, resolve)
        self.client = client

    async def _call(self, tool: str, **params: Any) -> CommandResult:
        response = await self.client.call_tool(tool, params)
        if response.is_error or not response.structured_content:
            raise rejected("MCP_UNAVAILABLE")
        return CommandResult.model_validate(response.structured_content)

    async def describe(self, operation: str) -> dict:
        return _success(await self._call("describe_operation", operation_id=operation))

    async def _compile(self, op: str, params: dict) -> CommandResult:
        return await self._call("plan_operation", operation_id=op, inputs=params)

    async def _observe(self, op: str, params: dict) -> tuple[str, CommandResult, dict]:
        session = _success(await self._call("open_session"))["session_id"]
        try:
            result = await self._call("observe_operation", operation_id=op, inputs=params, session_id=session)
            page = _success(await self._call("read_evidence", session_id=session, detail=True))
            return session, result, page
        finally:
            _success(await self._call("close_session", session_id=session))
