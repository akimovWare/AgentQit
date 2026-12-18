"""Inspect registry contracts and invocation templates."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from qa_cli.discovery import AdmissionOption, KindOption, MutationOption, ServiceOption
from qa_cli.guides import invocation_hint, related_guides
from qa_cli.results import failure_result, finish_command, internal_failure, local_success
from qa_cli.selection import invocation_scope, selected_registries
from qa_cli.settings import Settings
from qa_runtime.authoring import registry_json_schema
from qa_runtime.contracts import CommandResult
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
    mutating: MutationOption = None,
    admission: AdmissionOption = None,
    kind: KindOption = None,
    search: Annotated[str | None, typer.Option("--search", help="Search operation IDs and purposes.")] = None,
    service: ServiceOption = None,
    limit: Annotated[
        int | None, typer.Option("--limit", help="Page size from 1 to 100. Search defaults to 20.")
    ] = None,
    offset: Annotated[int | None, typer.Option("--offset", help="Skip matching operations.")] = None,
    mode: Annotated[str | None, typer.Option("--mode", help="Search mode, ranked or substring.")] = None,
    output: Annotated[str | None, typer.Option("--output", help="json or human.")] = None,
) -> None:
    settings = Settings()
    started = time.monotonic_ns()
    try:
        loaded = OperationRegistry.load(selected_registries(settings, registry, product))
        if search is None and mode is None and limit is None and offset is None:
            # Legacy scripts use a complete listing, including filter-only requests.
            payload = {
                "operations": loaded.summaries(
                    mutating=mutating,
                    admissions=admission,
                    kinds=kind,
                    services=service,
                )
            }
        else:
            payload = loaded.search_page(
                search or "",
                limit=20 if limit is None else limit,
                offset=0 if offset is None else offset,
                mode="ranked" if mode is None else mode,
                mutating=mutating,
                admissions=admission,
                kinds=kind,
                services=service,
                include_parameters=True,
            )
        result = local_success("registry list", started, payload)
    except RuntimeFailure as error:
        result = failure_result("registry list", started, error)
    except Exception as error:
        result = failure_result("registry list", started, internal_failure(error))
    finish_command(result, output or settings.output)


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
