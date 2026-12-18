"""Session-owned runtimes for a deliberately narrow set of built-in reads."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio

from qa_runtime.contracts import ExitCode
from qa_runtime.credential_config import EnvironmentCredentialConfig
from qa_runtime.engine import QaRuntime
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import content_digest
from qa_runtime.models import OperationDefinition
from qa_runtime.ports.credentials import CredentialSource
from qa_runtime.security import SecretValue
from qa_runtime.workspace import Workspace


def can_reuse(workspace: Workspace, operation: OperationDefinition) -> bool:
    """Unknown composition, dynamic identities and stateful handlers stay per-call."""
    if not workspace.supports_session_reuse or operation.mutating:
        return False
    credentials = workspace.profile.credentials
    if credentials is not None and not isinstance(credentials, EnvironmentCredentialConfig):
        return False
    if operation.kind == "http":
        return str(operation.config.get("method")).upper() in {"GET", "HEAD", "OPTIONS"} and not any(
            parameter.location in {"credential-body", "header"} for parameter in operation.parameters.values()
        )
    return operation.kind == "db-query" and not (
        operation.config.get("columnDecoders") or operation.config.get("column_decoders")
    )


def revision(workspace: Workspace, operation: OperationDefinition) -> str:
    # The selected definition and configuration may change in an embedding
    # application. Avoid inspecting unrelated catalog entries on every read.
    return content_digest(
        {
            "profile": workspace.profile.model_dump(mode="json"),
            "operation": operation.model_dump(mode="json"),
            "auth": {key: value.model_dump(mode="json") for key, value in workspace.manifest.auth.items()},
        }
    )


class _Identity:
    """Pin only credentials actually used by this owner, lazily at dispatch."""

    def __init__(self, source: CredentialSource):
        self._source = source
        self._resolved: dict[str, SecretValue] = {}

    async def get(self, reference: str) -> SecretValue:
        if reference not in self._resolved:
            self._resolved[reference] = await self._source.get(reference)
        return self._resolved[reference]

    async def matches(self, source: CredentialSource) -> bool:
        try:
            for reference, previous in self._resolved.items():
                if await source.get(reference) != previous:
                    return False
        except RuntimeFailure:
            # A removed binding must not silently continue using the old pool.
            return False
        return True


@dataclass
class _Owner:
    revision: str
    identity: _Identity
    runtime: QaRuntime
    leases: int = 0
    retired: bool = False


class SessionRuntimes:
    """One owner per compatible operation in one task session."""

    def __init__(self) -> None:
        self._lock = anyio.Lock()
        self._owners: dict[str, _Owner] = {}
        self.warnings: list[str] = []

    async def _close(self, owner: _Owner) -> None:
        try:
            with anyio.fail_after(2, shield=True):
                await owner.runtime.aclose()
        except Exception:
            self.warnings.append("Session runtime cleanup failed. Inspect open resources before continuing.")

    async def _retire(self, operation_id: str) -> None:
        owner = self._owners.pop(operation_id)
        owner.retired = True
        if not owner.leases:
            await self._close(owner)

    @asynccontextmanager
    async def lease(
        self,
        workspace: Workspace,
        operation: OperationDefinition,
        credentials: Callable[[], CredentialSource],
        build: Callable[[CredentialSource], Awaitable[QaRuntime]],
        check_session: Callable[[], None],
    ) -> AsyncIterator[QaRuntime]:
        operation_id = operation.id
        key = revision(workspace, operation)

        def check_current() -> None:
            check_session()
            if (
                not can_reuse(workspace, operation)
                or workspace.registry.get(operation_id) is not operation
                or revision(workspace, operation) != key
            ):
                raise RuntimeFailure(
                    ExitCode.BLOCKED,
                    "SESSION_CONFIGURATION_CHANGED",
                    "Configuration changed during setup. Review the new operation before invoking it.",
                    execution_outcome="not_sent",
                    retry_advice="do_not_retry",
                )

        async with self._lock:
            check_current()
            owner = self._owners.get(operation_id)
            if owner and (owner.revision != key or not await owner.identity.matches(credentials())):
                await self._retire(operation_id)
                await anyio.lowlevel.checkpoint_if_cancelled()
                check_current()
                owner = None
            if owner is None:
                identity = _Identity(credentials())
                # Publish only after successful composition. build_runtime owns
                # cleanup of partial allocations, including on cancellation.
                owner = _Owner(key, identity, await build(identity))
                try:
                    await anyio.lowlevel.checkpoint_if_cancelled()
                    check_current()
                except BaseException:
                    await self._close(owner)
                    raise
                self._owners[operation_id] = owner
            owner.leases += 1
        try:
            yield owner.runtime
        except BaseException:
            # Never lend a cancelled operation's transport to a new caller.
            if self._owners.get(operation_id) is owner:
                await self._retire(operation_id)
            raise
        finally:
            owner.leases -= 1
            if owner.retired and not owner.leases:
                await self._close(owner)

    async def aclose(self) -> None:
        # The session manager stops admission and drains active calls first.
        cancelled = None
        for operation_id in tuple(self._owners):
            try:
                await self._retire(operation_id)
            except anyio.get_cancelled_exc_class() as error:
                cancelled = error
        if cancelled is not None:
            raise cancelled
