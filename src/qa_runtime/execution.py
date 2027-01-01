"""Operation lifecycle shared by product and workspace applications."""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import anyio

from qa_runtime.access import OperationGrant
from qa_runtime.contracts import CommandResult, ExitCode, ResultStatus
from qa_runtime.engine import QaRuntime
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import EvidenceScope, PendingDurabilityFailure, RunStore, journal_io
from qa_runtime.models import ExecutionContext, OperationDefinition
from qa_runtime.security import redact_command_result
from qa_runtime.sessions import TaskSession

type OperationMode = Literal["plan", "doctor", "invoke", "checkpoint"]
_CLEANUP_TIMEOUT_SECONDS = 2.0


def failure_result(
    command: str,
    error: Exception,
    started_at: datetime,
    started: float,
    *,
    context: ExecutionContext | None = None,
) -> CommandResult:
    failure = (
        error
        if isinstance(error, RuntimeFailure)
        else RuntimeFailure(
            ExitCode.INTERNAL_ERROR,
            "INTERNAL_ERROR",
            "An unexpected application error occurred",
            source="application",
        )
    )
    return redact_command_result(
        CommandResult.failure(
            command=command,
            run_id=context.run_id if context else f"run_{uuid.uuid4().hex}",
            environment=context.environment if context else "unknown",
            correlation=context.correlation if context else None,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            exit_code=failure.exit_code,
            error=failure.as_error_item(),
            status=(
                ResultStatus.BLOCKED
                if failure.exit_code == ExitCode.BLOCKED
                else ResultStatus.TIMEOUT
                if failure.code.endswith("_TIMEOUT")
                else ResultStatus.FAILURE
            ),
        )
    )


async def close_with_warning(close: Callable[[], Awaitable[None]], result: CommandResult | None) -> None:
    """Shield cleanup, preserving caller cancellation and any known outcome."""
    try:
        with anyio.move_on_after(_CLEANUP_TIMEOUT_SECONDS, shield=True) as cleanup:
            await close()
        if not cleanup.cancel_called:
            return
    except Exception:
        pass
    if result is not None:
        result.warnings.append(
            "Resource cleanup failed. Inspect open resources before continuing. Do not repeat a completed operation."
        )


def _timeout(definition: OperationDefinition, context: ExecutionContext | None, allow_mutation: bool) -> RuntimeFailure:
    executing = context is not None
    effect_possible = executing and definition.mutating and allow_mutation and context.environment == "qa"
    return RuntimeFailure(
        ExitCode.ENVIRONMENT_UNAVAILABLE,
        "OPERATION_TIMEOUT",
        "Operation exceeded its overall execution budget",
        source="application",
        operation=definition.id,
        execution_outcome="unknown" if effect_possible else (None if executing else "not_sent"),
        retry_advice="read_state_first" if effect_possible else ("safe" if not definition.mutating else "do_not_retry"),
        retryable=not definition.mutating,
    )


async def execute_operation(
    runtime: QaRuntime,
    definition: OperationDefinition,
    params: dict[str, Any],
    *,
    mode: OperationMode = "invoke",
    allow_mutation: bool = False,
    timeout_seconds: float | None = None,
    session: TaskSession | None = None,
    session_owned: bool = False,
    check_session: Callable[[bool], None] | None = None,
    run: tuple[Path, EvidenceScope] | None = None,
    plan_environment: str = "local",
    plan_details: dict[str, Any] | None = None,
    grant: OperationGrant | None = None,
) -> CommandResult:
    """Execute with a session lease or close the single-use runtime after evidence."""
    started_at, started = datetime.now(UTC), time.monotonic()
    operation_id = definition.id
    command = f"{mode} {operation_id}"
    journal = session.journal if session is not None else None
    context = attempt = result = None

    dispatch_ready = False

    async def record_input(requested: dict[str, Any], effective: dict[str, Any] | None) -> None:
        nonlocal attempt, dispatch_ready
        # Sessions count rejected calls too. Reserve before the worker yields
        # so concurrent calls cannot all pass the same operation limit.
        if effective is None and session is None:
            return
        published = False

        def begin():
            nonlocal published
            try:
                record = journal.begin(operation_id, effective or {}, requested_input=requested, started_at=started_at)
            except PendingDurabilityFailure:
                published = True
                raise
            published = True
            return record

        if session is not None:
            session.operation_count += 1
        try:
            attempt = await journal_io(begin)
        finally:
            if session is not None and not published:
                session.operation_count -= 1
        # A deadline or cancellation during a durable pending write must
        # prevent dispatch, including handlers without their own checkpoint.
        await anyio.lowlevel.checkpoint()
        if check_session is not None:
            check_session(True)
        dispatch_ready = effective is not None

    try:
        if mode in {"plan", "doctor"}:
            payload = {
                **(plan_details or {}),
                "operation": operation_id,
                "kind": definition.kind,
                "mutating": definition.mutating,
                "network_checked": False,
            }
            if mode == "plan":
                payload["input"] = runtime.public_input(operation_id, runtime.validate_input(operation_id, params))
            result = CommandResult.success(
                command=command,
                run_id=f"run_{uuid.uuid4().hex}",
                environment=plan_environment,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                result=payload,
            )
        else:
            if check_session is not None:
                check_session(False)
            if run is not None:
                directory, scope = run
                journal = RunStore(directory, redactor=runtime)
                await journal_io(journal.initialize, scope)
                await anyio.lowlevel.checkpoint_if_cancelled()
            dispatch_ready = journal is None
            context = runtime.new_context(session_id=session.id if session is not None else None)
            with anyio.fail_after(timeout_seconds):
                result = await runtime._invoke_with_context(
                    operation_id,
                    params,
                    context=context,
                    allow_mutation=allow_mutation,
                    capture_only=mode == "checkpoint",
                    record_input=record_input if journal is not None else None,
                )
    except TimeoutError:
        error = _timeout(definition, context if dispatch_ready else None, allow_mutation)
        result = failure_result(command, error, started_at, started, context=context)
    except Exception as error:
        result = failure_result(command, error, started_at, started, context=context)
    finally:
        try:
            # Leave the pending attempt intact on external cancellation. Once
            # dispatch has returned, record the outcome before awaiting cleanup.
            if result is not None and grant is not None and mode == "invoke":
                grant.project(result)
            if result is not None and attempt is not None:
                result = runtime.redact_result(result)
                if session is not None and session.opaque_evidence:
                    result.evidence.append(attempt.attempt_id)
                else:
                    result.evidence.append(journal.reference(attempt.attempt_id))
                try:
                    await journal_io(journal.finish, attempt, result)
                except Exception:
                    result.evidence.pop()
                    result.warnings.append(
                        "Evidence completion failed. Inspect the pending attempt and application state before retrying."
                    )
        finally:
            if not session_owned:
                await close_with_warning(runtime.aclose, result)
    return runtime.redact_result(result)
