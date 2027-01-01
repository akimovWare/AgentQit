"""Supported asyncio embedding API. See docs/python-api.md for the v1 contract."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any, Final, Literal, Self

import anyio
from pydantic import BaseModel

from qa_runtime.access import WorkspaceAccess, denied
from qa_runtime.application import WorkspaceApplication
from qa_runtime.artifacts import ArtifactInfo
from qa_runtime.contracts import CommandResult, ErrorItem, ExitCode, ResultStatus
from qa_runtime.errors import RuntimeFailure
from qa_runtime.lifecycle import drain
from qa_runtime.models import OperationDefinition, ParameterDefinition
from qa_runtime.ports.http import HttpPort
from qa_runtime.sessions import BrowserFactory
from qa_runtime.workspace import Workspace

API_VERSION: Final = "qa.python/v1"
__all__ = [
    "API_VERSION",
    "AgentQit",
    "CommandResult",
    "ErrorItem",
    "ExitCode",
    "OperationDefinition",
    "OperationPage",
    "OperationSummary",
    "ParameterDefinition",
    "ResultStatus",
    "RuntimeFailure",
    "Session",
]


class OperationSummary(BaseModel):
    id: str
    kind: str
    purpose: str
    mutating: bool
    admission: str


class OperationPage(BaseModel):
    operations: list[OperationSummary]
    limit: int
    offset: int
    total: int


class AgentQit:
    """One trusted workspace on one event loop. Enter once and use a session for execution."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        mutations_allowed: bool = False,
        env: Mapping[str, str] | None = None,
        http_factory: Callable[[], HttpPort] | None = None,
        browser_factory: BrowserFactory | None = None,
        access: WorkspaceAccess | None = None,
    ) -> None:
        self._path = Path(workspace)
        self._mutations_allowed = mutations_allowed is True
        self._env = env
        self._http_factory = http_factory
        self._browser_factory = browser_factory
        self._access = access
        self._entered = self._closed = False
        self._app: WorkspaceApplication | None = None

    async def __aenter__(self) -> Self:
        if self._entered or self._closed:
            raise RuntimeError("Use a new AgentQit instance for each workspace context")
        self._entered = True
        try:
            workspace = await anyio.to_thread.run_sync(partial(Workspace.load, self._path, env=self._env))
        except RuntimeFailure:
            raise
        except Exception:
            raise RuntimeFailure(
                ExitCode.INTERNAL_ERROR, "WORKSPACE_SETUP_FAILED", "Could not load workspace"
            ) from None
        if self._closed:
            raise RuntimeError("Workspace closed during setup")
        self._app = WorkspaceApplication(
            workspace,
            env=self._env,
            http_factory=self._http_factory,
            mutations_allowed=self._mutations_allowed,
            browser_factory=self._browser_factory,
            access=self._access,
        )
        self._sweeper = asyncio.create_task(self._app.sessions.sweep())
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Stop admission, drain active sessions and release all workspace-owned resources."""
        self._closed = True
        if self._app is not None:
            await drain(self._shutdown(self._app))

    async def _shutdown(self, app: WorkspaceApplication) -> None:
        try:
            await app.aclose()
        finally:
            await self._sweeper

    def _application(self) -> WorkspaceApplication:
        if self._app is None or self._closed:
            raise RuntimeError("Enter and use AgentQit within its async context")
        return self._app

    async def search(
        self,
        query: str = "",
        *,
        limit: int = 20,
        offset: int = 0,
        kinds: list[str] | None = None,
        services: list[str] | None = None,
        admissions: list[str] | None = None,
        mutating: bool | None = None,
        mode: Literal["ranked", "substring"] = "ranked",
    ) -> OperationPage:
        """Filter and search bounded catalog metadata without building a runtime."""
        return OperationPage.model_validate(
            self._application().list_operations(
                query,
                limit=limit,
                offset=offset,
                kinds=kinds,
                services=services,
                admissions=admissions,
                mutating=mutating,
                mode=mode,
            )
        )

    async def describe(self, operation_id: str) -> OperationDefinition:
        """Read a detached typed definition with sensitive defaults masked."""
        app = self._application()
        if app.access is not None:
            app.access.require(operation_id)
        return app.workspace.registry.typed_description(operation_id)

    async def plan(self, operation_id: str, inputs: dict[str, Any] | None = None) -> CommandResult:
        """Compile and validate locally without credentials or transport I/O."""
        return await self._application().plan(operation_id, inputs if inputs is not None else {})

    def session(self, *, browser: bool = False) -> Session:
        """Create a one-use task context. Browsers require an explicitly configured workspace."""
        self._application()
        return Session(self, browser=browser)


class Session:
    """A workspace-owned execution and evidence scope, created by AgentQit.session()."""

    def __init__(self, owner: AgentQit, *, browser: bool) -> None:
        self._owner = owner
        self._browser = browser is True
        self._id: str | None = None
        self._entered = self._closed = False
        self.close_result: CommandResult | None = None

    async def __aenter__(self) -> Self:
        if self._entered or self._closed:
            raise RuntimeError("Use a new session for each task context")
        self._entered = True
        self._app = self._owner._application()
        opened = await self._app.open_session(browser=self._browser, opaque_evidence=True)
        if opened.error is not None:
            raise RuntimeFailure(ExitCode(opened.exit_code), **opened.error.model_dump())
        assert isinstance(opened.result, dict)
        self._id = opened.result["session_id"]
        if self._closed:
            await self.aclose()
            raise RuntimeError("Session closed during setup")
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.aclose()

    @property
    def id(self) -> str:
        if self._id is None:
            raise RuntimeError("Enter the session before using it")
        return self._id

    async def aclose(self) -> None:
        """Drain active calls and retain the close outcome, including any cleanup warnings."""
        self._closed = True
        if self._id is not None and self.close_result is None:
            await drain(self._finish())

    async def _finish(self) -> None:
        # Retain the outcome even if the caller is cancelled during shutdown.
        self.close_result = await self._app.close_session(self.id, wait=True)

    def _application(self) -> WorkspaceApplication:
        if self._closed:
            raise RuntimeError("This task session is closed")
        return self._owner._application()

    async def observe(self, operation_id: str, inputs: dict[str, Any] | None = None) -> CommandResult:
        """Observe a declared read. Writes are always rejected by this method."""
        return await self._application().observe(operation_id, inputs if inputs is not None else {}, session_id=self.id)

    async def invoke(
        self, operation_id: str, inputs: dict[str, Any] | None = None, *, allow_mutation: bool = False
    ) -> CommandResult:
        """Invoke once. A write requires independent host permission, caller opt-in and QA."""
        return await self._application().invoke(
            operation_id,
            inputs if inputs is not None else {},
            allow_mutation=allow_mutation is True,
            session_id=self.id,
        )

    async def checkpoint(self, operation_id: str) -> CommandResult:
        """Capture the handler's checkpoint without invoking the operation."""
        return await self._application().capture(operation_id, session_id=self.id)

    async def read_artifact(self, artifact_id: str) -> tuple[ArtifactInfo, bytes]:
        """Read an owned artifact by ID while the workspace remains open."""
        app = self._owner._application()
        if app.access is None:
            raise denied()
        return await app.sessions.read_artifact(self.id, artifact_id)

    async def evidence(self, *, limit: int = 20, offset: int = 0, detail: bool = False) -> CommandResult:
        """Read a bounded page, including after task close while the workspace is still open."""
        return await anyio.to_thread.run_sync(
            partial(
                self._owner._application().read_evidence, self.id, limit=limit, offset=offset, detail=detail is True
            )
        )
