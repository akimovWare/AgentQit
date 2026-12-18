"""Inspect registry contracts and invocation templates."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from qa_cli.guides import invocation_hint, related_guides
from qa_cli.results import failure_result, finish_command, internal_failure, local_success
from qa_cli.selection import invocation_scope, selected_registries
from qa_cli.settings import Settings
from qa_runtime.authoring import registry_json_schema
from qa_runtime.contracts import CommandResult, ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.profile import ProfileLoader
from qa_runtime.registry import OperationRegistry

registry_app = typer.Typer(help="Inspect versioned operation registries.", no_args_is_help=False)


@registry_app.command("schema", help="Return a JSON Schema for registry YAML and standard transport configs.")
def registry_schema(output: Annotated[str | None, typer.Option("--output")] = None) -> None:
    started = time.monotonic_ns()
    try:
        result = local_success("registry schema", started, {"schema": registry_json_schema()})
    except Exception as error:
        result = failure_result("registry schema", started, internal_failure(error))
    finish_command(result, output or Settings().output)


@registry_app.command("list", help="List operations and their agent admission, safety and input summary.")
def list_registry(
    registry: Annotated[
        list[Path] | None,
        typer.Option("--registry", help="Registry YAML file or directory; repeatable."),
    ] = None,
    product: Annotated[str | None, typer.Option("--product", help="Installed product package name.")] = None,
    mutating: Annotated[
        bool | None,
        typer.Option("--mutating/--read-only", help="Filter by mutation safety marker."),
    ] = None,
    admission: Annotated[
        list[str] | None,
        typer.Option("--admission", help="Filter by admission; repeatable."),
    ] = None,
    kind: Annotated[
        list[str] | None,
        typer.Option("--kind", help="Filter by operation handler kind; repeatable."),
    ] = None,
    search: Annotated[
        str | None,
        typer.Option("--search", help="Case-insensitive substring in operation id or purpose."),
    ] = None,
    service: Annotated[
        list[str] | None,
        typer.Option("--service", help="Filter HTTP operations by config.service; repeatable."),
    ] = None,
    output: Annotated[str | None, typer.Option("--output", help="json or human.")] = None,
) -> None:
    settings = Settings()
    selected_output = output or settings.output
    started = time.monotonic_ns()
    started_at = datetime.now(UTC)
    try:
        admissions = set(admission or [])
        allowed_admissions = {"prototype", "diagnostic", "agent-read", "agent-mutate", "expert-only"}
        invalid_admissions = sorted(admissions - allowed_admissions)
        if invalid_admissions:
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "INVALID_ADMISSION_FILTER",
                f"unknown admission values: {', '.join(invalid_admissions)}",
                source="cli",
            )
        loaded = OperationRegistry.load(selected_registries(settings, registry, product))
        finished_at = datetime.now(UTC)
        result = CommandResult.success(
            command="registry list",
            run_id=f"run_{uuid.uuid4().hex}",
            environment="local",
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=max(0, (time.monotonic_ns() - started) // 1_000_000),
            result={
                "operations": loaded.summaries(
                    mutating=mutating,
                    admissions=admissions,
                    kinds={value.strip().lower() for value in kind or [] if value.strip()},
                    search=search,
                    services={value.strip() for value in service or [] if value.strip()},
                )
            },
        )
    except RuntimeFailure as error:
        result = failure_result("registry list", started, error)
    except Exception as error:
        result = failure_result("registry list", started, internal_failure(error))
    finish_command(result, selected_output)


@registry_app.command(help="Show the exact operation contract and a ready-to-fill invocation template.")
def describe(
    operation: Annotated[str, typer.Argument(help="Registry operation id.")],
    registry: Annotated[
        list[Path] | None,
        typer.Option("--registry", help="Registry YAML file or directory; repeatable."),
    ] = None,
    product: Annotated[str | None, typer.Option("--product", help="Installed product package name.")] = None,
    profile: Annotated[
        str | None,
        typer.Option("--profile", help="Optional profile used to resolve effective caller input."),
    ] = None,
    profiles_dir: Annotated[Path | None, typer.Option("--profiles-dir", help="Override the profile directory.")] = None,
    output: Annotated[str | None, typer.Option("--output", help="json or human.")] = None,
) -> None:
    settings = Settings()
    selected_output = output or settings.output
    started = time.monotonic_ns()
    started_at = datetime.now(UTC)
    try:
        scope = invocation_scope(settings, registry, product, profile, profiles_dir)
        loaded = OperationRegistry.load(scope.registry_paths)
        definition = loaded.get(operation)
        loaded_profile = None
        if profile is not None:
            loaded_profile = ProfileLoader(scope.profiles_dir).load(scope.profile_name)
        description = loaded.describe(operation)
        description["invocation"] = invocation_hint(definition, loaded_profile, scope=scope)
        description["guides"] = related_guides(scope.product, operation)
        result = CommandResult.success(
            command=f"registry describe {operation}",
            run_id=f"run_{uuid.uuid4().hex}",
            environment=loaded_profile.environment if loaded_profile is not None else "local",
            started_at=started_at,
            finished_at=datetime.now(UTC),
            duration_ms=max(0, (time.monotonic_ns() - started) // 1_000_000),
            result=description,
        )
    except RuntimeFailure as error:
        result = failure_result(f"registry describe {operation}", started, error)
    except Exception as error:
        result = failure_result(f"registry describe {operation}", started, internal_failure(error))
    finish_command(result, selected_output)
