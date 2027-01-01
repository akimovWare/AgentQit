"""Host-issued capabilities for one workspace owner. Never deserialized from client input."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from qa_runtime.contracts import CommandResult, ErrorItem, ExitCode, ResultStatus
from qa_runtime.errors import RuntimeFailure
from qa_runtime.models import RegistryDocument
from qa_runtime.registry import OperationRegistry
from qa_runtime.workspace import Workspace


def denied() -> RuntimeFailure:
    return RuntimeFailure(
        ExitCode.BLOCKED,
        "ACCESS_DENIED",
        "Outside the host grant.",
        source="access",
        execution_outcome="not_sent",
        retry_advice="do_not_retry",
    )


@dataclass(frozen=True)
class OperationGrant:
    operation: str
    project_result: Callable[[Any], dict]
    # Exact input binding, independent of catalog admission and caller flags.
    subject: tuple[str, str] | None = None
    mutating: bool = False

    def project(self, result: CommandResult) -> None:
        """Reduce the response before journaling or returning it. Discard backend error details."""
        if result.error is not None:
            result.result = None
            error = result.error
            result.error = ErrorItem(
                code=error.code,
                message="Scoped operation failed.",
                execution_outcome=error.execution_outcome,
                retry_advice=error.retry_advice,
                retryable=error.retryable,
            )
            return
        try:
            result.result = self.project_result(result.result)
        except Exception:
            result.result = None
            result.status = ResultStatus.FAILURE
            result.exit_code = ExitCode.ENVIRONMENT_UNAVAILABLE
            result.error = ErrorItem(
                code="INVALID_OBSERVATION",
                message="Response does not match the authorized observation.",
                execution_outcome="unknown" if self.mutating else None,
                retry_advice="read_state_first" if self.mutating else "do_not_retry",
            )


@dataclass(frozen=True)
class WorkspaceAccess:
    """One trusted host binding. Use a separate application and profile per principal."""

    project: str
    product: str
    grants: tuple[OperationGrant, ...]
    evidence: bool = False
    artifacts: bool = False

    def restrict(self, workspace: Workspace) -> Workspace:
        if (
            workspace.manifest.name != self.project
            or workspace.manifest.product != self.product
            or workspace.manifest.registry is not None
            or len({g.operation for g in self.grants}) != len(self.grants)
        ):
            raise denied()
        selected = []
        for grant in self.grants:
            definition = workspace.registry.get(grant.operation)
            if definition.mutating != grant.mutating or (definition.kind == "browser" and not self.artifacts):
                raise denied()
            if grant.subject and grant.subject[0] not in definition.parameters:
                raise denied()
            selected.append(definition.model_copy(deep=True))
        registry = OperationRegistry(
            RegistryDocument(
                apiVersion="qa.runtime/v1",
                kind="OperationRegistry",
                operations=selected,
                codecs=workspace.registry.codecs(),
            )
        )
        return replace(workspace, registry=registry)

    def require(self, operation: str, inputs: dict[str, Any] | None = None) -> OperationGrant:
        grant = next((g for g in self.grants if g.operation == operation), None)
        if grant is None:
            raise denied()
        if inputs is not None and grant.subject is not None:
            key, value = grant.subject
            actual = inputs.get(key)
            if type(actual) is not str or actual != value:
                raise denied()
        return grant
