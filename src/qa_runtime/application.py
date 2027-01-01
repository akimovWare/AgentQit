"""Shared workspace execution for CLI, MCP and Python hosts."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Unpack

from qa_runtime.access import WorkspaceAccess, denied
from qa_runtime.adapters.credential_helper import UnavailableCredentialSource
from qa_runtime.adapters.environment import EnvironmentCredentialSource
from qa_runtime.adapters.vault import VaultCliCredentialSource
from qa_runtime.bootstrap import build_runtime
from qa_runtime.contracts import CommandResult, ExitCode, ResultStatus
from qa_runtime.credential_config import EnvironmentCredentialConfig
from qa_runtime.discovery import SearchFilters
from qa_runtime.errors import RuntimeFailure
from qa_runtime.execution import OperationMode, execute_operation, failure_result
from qa_runtime.handlers.browser import BrowserOperationHandler
from qa_runtime.ports.credentials import CredentialSource
from qa_runtime.ports.http import HttpPort
from qa_runtime.security import SecretRedactor, redact_command_result
from qa_runtime.session_runtimes import can_reuse
from qa_runtime.sessions import BrowserFactory, SessionManager
from qa_runtime.workspace import Workspace


def local_result(command: str, payload: Any, *, environment: str = "local") -> CommandResult:
    now = datetime.now(UTC)
    return redact_command_result(
        CommandResult.success(
            command=command,
            run_id=f"run_{uuid.uuid4().hex}",
            environment=environment,
            started_at=now,
            finished_at=now,
            duration_ms=0,
            result=payload,
        )
    )


class WorkspaceApplication:
    def __init__(
        self,
        workspace: Workspace,
        *,
        env: Mapping[str, str] | None = None,
        http_factory: Callable[[], HttpPort] | None = None,
        mutations_allowed: bool = False,
        browser_factory: BrowserFactory | None = None,
        access: WorkspaceAccess | None = None,
        session_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.access = access
        if access is not None:
            workspace = access.restrict(workspace)
        self.workspace = workspace
        self._env, self._http_factory = env, http_factory
        self._mutations_allowed = mutations_allowed
        self._closed = False
        self.sessions = SessionManager(workspace, browser_factory=browser_factory, clock=session_clock, access=access)

        def components(profile, credentials, redactor):
            result = workspace.plugin.build_components(profile, credentials, redactor)
            if workspace.manifest.browser is not None:
                result.handlers.append(BrowserOperationHandler(self.sessions, credentials))
            return result

        self._plugin = replace(workspace.plugin, runtime_factory=components)

    def list_operations(
        self, query: str = "", *, limit: int = 20, offset: int = 0, **filters: Unpack[SearchFilters]
    ) -> dict[str, Any]:
        return self.workspace.registry.search_page(query, limit=limit, offset=offset, **filters)

    def describe_operation(self, operation_id: str) -> dict[str, Any]:
        if self.access is not None:
            self.access.require(operation_id)
        return SecretRedactor().redact(self.workspace.registry.describe(operation_id))

    async def plan(self, operation_id: str, params: dict[str, Any]) -> CommandResult:
        return await self._execute(operation_id, params, mode="plan")

    async def check(self, operation_id: str) -> CommandResult:
        return await self._execute(operation_id, {}, mode="doctor")

    async def observe(
        self, operation_id: str, params: dict[str, Any], *, session_id: str | None = None
    ) -> CommandResult:
        started_at, started = datetime.now(UTC), time.monotonic()
        try:
            if self.access is not None:
                self.access.require(operation_id)
            if self.workspace.registry.get(operation_id).mutating:
                raise RuntimeFailure(
                    ExitCode.BLOCKED,
                    "READ_ONLY_TOOL",
                    "Use the explicit mutation tool for an authorized write",
                    execution_outcome="not_sent",
                    retry_advice="do_not_retry",
                )
            return await self.invoke(operation_id, params, session_id=session_id)
        except Exception as error:
            return failure_result("invoke", error, started_at, started)

    async def invoke(
        self,
        operation_id: str,
        params: dict[str, Any],
        *,
        allow_mutation: bool = False,
        session_id: str | None = None,
    ) -> CommandResult:
        return await self._execute(operation_id, params, allow_mutation=allow_mutation, session_id=session_id)

    async def capture(self, operation_id: str, *, session_id: str | None = None) -> CommandResult:
        return await self._execute(operation_id, {}, mode="checkpoint", session_id=session_id)

    async def open_session(self, *, browser: bool = False, opaque_evidence: bool = False) -> CommandResult:
        started_at, started = datetime.now(UTC), time.monotonic()
        try:
            payload = await self.sessions.open(browser=browser, opaque_evidence=opaque_evidence)
            return local_result("session open", payload)
        except TimeoutError:
            return failure_result(
                "session open",
                RuntimeFailure(
                    ExitCode.ENVIRONMENT_UNAVAILABLE,
                    "BROWSER_START_TIMEOUT",
                    "Browser startup exceeded its budget",
                    source="browser",
                    execution_outcome="not_sent",
                ),
                started_at,
                started,
            )
        except Exception as error:
            return failure_result("session open", error, started_at, started)

    async def close_session(self, session_id: str, *, wait: bool = False) -> CommandResult:
        started_at, started = datetime.now(UTC), time.monotonic()
        try:
            payload = await self.sessions.close(session_id, wait=wait)
            result = local_result("session close", payload)
            result.warnings.extend(payload["warnings"])
            if result.warnings:
                result.status, result.exit_code = ResultStatus.PARTIAL, ExitCode.PARTIAL
            return result
        except Exception as error:
            return failure_result("session close", error, started_at, started)

    def read_evidence(
        self, session_id: str, *, limit: int = 20, offset: int = 0, detail: bool = False
    ) -> CommandResult:
        """Read and redact a bounded page in the interface's worker thread."""
        started_at, started = datetime.now(UTC), time.monotonic()
        try:
            page = self.sessions.evidence(session_id, limit=limit, offset=offset, detail=detail)
            return local_result("session evidence", page)
        except Exception as error:
            return failure_result("session evidence", error, started_at, started)

    def _credentials(self):
        config = self.workspace.profile.credentials
        if config is None:
            return UnavailableCredentialSource()
        if isinstance(config, EnvironmentCredentialConfig):
            return EnvironmentCredentialSource(config, self._env)
        return VaultCliCredentialSource(config, executable=Path("vault"), env=self._env)

    async def _execute(
        self,
        operation_id: str,
        params: dict[str, Any],
        *,
        allow_mutation: bool = False,
        mode: OperationMode = "invoke",
        session_id: str | None = None,
    ) -> CommandResult:
        started_at, started = datetime.now(UTC), time.monotonic()
        session = None
        try:
            if self._closed:
                raise RuntimeFailure(ExitCode.ENVIRONMENT_UNAVAILABLE, "APPLICATION_CLOSED", "Application is closed")
            grant = None
            if self.access is not None:
                if mode not in ("plan", "invoke") or (mode == "invoke" and session_id is None):
                    raise denied()
                params = deepcopy(params)
                grant = self.access.require(operation_id, params)
            definition = self.workspace.registry.get(operation_id)
            if definition.mutating and mode == "invoke" and not self._mutations_allowed:
                raise RuntimeFailure(
                    ExitCode.BLOCKED,
                    "HOST_MUTATION_BLOCKED",
                    "The application host has not enabled mutation for this task",
                    source="application",
                    execution_outcome="not_sent",
                    retry_advice="do_not_retry",
                )
            check_session = None
            if session_id is not None:
                session = self.sessions.acquire(session_id)
                check_session = partial(self.sessions.check_operation, session)
                check_session()
            reusable = (
                session is not None
                and mode == "invoke"
                and self._http_factory is None
                and can_reuse(self.workspace, definition)
            )

            async def build(credentials: CredentialSource):
                registry = self.workspace.registry
                return await build_runtime(
                    self._plugin,
                    self.workspace.profile,
                    registry.snapshot(operation_id) if reusable else registry,
                    credentials,
                    operation_ids=(operation_id,),
                    http_port=self._http_factory() if self._http_factory else None,
                    redactor=session.redactor if session is not None else None,
                )

            ownership = (
                session.runtimes.lease(self.workspace, definition, self._credentials, build, check_session)
                if reusable
                else nullcontext(await build(self._credentials()))
            )
            async with ownership as runtime:
                budget = self.workspace.manifest.limits.operation_timeout_seconds
                if session is not None:
                    budget = min(budget, self.sessions.remaining_seconds(session))
                return await execute_operation(
                    runtime,
                    definition,
                    params,
                    mode=mode,
                    allow_mutation=allow_mutation,
                    session=session,
                    session_owned=reusable,
                    check_session=check_session,
                    timeout_seconds=budget,
                    plan_environment=self.workspace.profile.environment,
                    grant=grant,
                )
        except Exception as error:
            if isinstance(error, RuntimeFailure) and error.code == "SESSION_EXPIRED":
                await self.sessions.reap_expired()
            return failure_result(f"{mode} {operation_id}", error, started_at, started)
        finally:
            if session is not None:
                self.sessions.release(session)
                if session.status == "expired":
                    await self.sessions.reap_expired()

    async def aclose(self) -> None:
        self._closed = True
        await self.sessions.aclose()
