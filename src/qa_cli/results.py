"""Normalize local CLI results and map their exit codes to Typer."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import typer

from qa_cli.renderers import render
from qa_runtime.contracts import CommandResult, ExitCode
from qa_runtime.errors import RuntimeFailure


def failure_result(command: str, started: int, error: RuntimeFailure) -> CommandResult:
    return CommandResult.failure(
        command=command,
        run_id=f"run_{uuid.uuid4().hex}",
        duration_ms=max(0, (time.monotonic_ns() - started) // 1_000_000),
        exit_code=error.exit_code,
        error=error.as_error_item(),
    )


def internal_failure(error: Exception) -> RuntimeFailure:
    return RuntimeFailure(
        ExitCode.INTERNAL_ERROR,
        "INTERNAL_ERROR",
        f"unexpected runtime error ({type(error).__name__})",
        source="runtime",
    )


def local_success(command: str, started: int, payload: Any, environment: str = "local") -> CommandResult:
    elapsed = max(0, (time.monotonic_ns() - started) // 1_000_000)
    finished = datetime.now(UTC)
    return CommandResult.success(
        command=command,
        run_id=f"run_{uuid.uuid4().hex}",
        environment=environment,
        started_at=finished - timedelta(milliseconds=elapsed),
        finished_at=finished,
        duration_ms=elapsed,
        result=payload,
    )


def finish_command(result: CommandResult, output: str) -> None:
    render(result, output)
    if result.exit_code:
        raise typer.Exit(result.exit_code)
