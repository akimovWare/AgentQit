"""Validate, dispatch or checkpoint a single product operation."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated

import anyio
import typer

from qa_cli.execution import execute, plan_operation
from qa_cli.inputs import command_input
from qa_cli.results import failure_result, finish_command, internal_failure
from qa_cli.selection import invocation_scope, selected_registries
from qa_cli.settings import Settings
from qa_cli.uploads import UploadOption
from qa_runtime import plugins
from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.registry import OperationRegistry


def invoke(
    operation: Annotated[str, typer.Argument(help="Registry operation id.")],
    param: Annotated[
        list[str] | None,
        typer.Option("--param", "-p", help="Operation input as KEY=VALUE; repeatable."),
    ] = None,
    input_json: Annotated[
        str | None,
        typer.Option("--input-json", help="Operation input as one JSON object."),
    ] = None,
    input_file: Annotated[Path | None, typer.Option("--input-file", help="JSON input file, or - for stdin.")] = None,
    upload: UploadOption = None,
    after_cursor: Annotated[
        Path | None,
        typer.Option("--after-cursor", help="Checkpoint JSON file for a declared after-cursor input."),
    ] = None,
    run_dir: Annotated[Path | None, typer.Option("--run-dir", help="Persist a pending attempt and its result.")] = None,
    profile: Annotated[str | None, typer.Option("--profile", help="Profile name under the profiles directory.")] = None,
    profiles_dir: Annotated[Path | None, typer.Option("--profiles-dir", help="Override the profile directory.")] = None,
    registry: Annotated[
        list[Path] | None,
        typer.Option("--registry", help="Registry YAML file or directory; repeatable."),
    ] = None,
    product: Annotated[str | None, typer.Option("--product", help="Installed product package name.")] = None,
    output: Annotated[str | None, typer.Option("--output", help="json or human.")] = None,
    allow_mutation: Annotated[
        bool,
        typer.Option("--allow-mutation", help="Allow a registry-marked mutating operation."),
    ] = False,
) -> None:
    settings = Settings()
    selected_output = output or settings.output
    if selected_output not in {"json", "human"}:
        raise typer.BadParameter("must be 'json' or 'human'", param_hint="--output")
    command = f"invoke {operation}"
    started = time.monotonic_ns()
    try:
        params = command_input(param or [], input_json, input_file, after_cursor)
        selected_product = plugins.select_product(product or settings.product)
        result = anyio.run(
            execute,
            operation,
            profile or settings.profile,
            profiles_dir or settings.profiles_dir,
            selected_registries(settings, registry, product),
            params,
            allow_mutation,
            selected_product,
            settings.credential_helper,
            run_dir,
            False,
            upload,
        )
    except RuntimeFailure as error:
        result = failure_result(command, started, error)
    except Exception as error:
        result = failure_result(command, started, internal_failure(error))
    finish_command(result, selected_output)


def plan(
    operation: Annotated[str, typer.Argument(help="Registry operation id.")],
    param: Annotated[list[str] | None, typer.Option("--param", "-p")] = None,
    input_json: Annotated[str | None, typer.Option("--input-json")] = None,
    input_file: Annotated[Path | None, typer.Option("--input-file", help="JSON file, or - for stdin.")] = None,
    upload: UploadOption = None,
    after_cursor: Annotated[Path | None, typer.Option("--after-cursor")] = None,
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    profiles_dir: Annotated[Path | None, typer.Option("--profiles-dir")] = None,
    registry: Annotated[list[Path] | None, typer.Option("--registry")] = None,
    product: Annotated[str | None, typer.Option("--product")] = None,
    output: Annotated[str | None, typer.Option("--output")] = None,
) -> None:
    settings = Settings()
    started = time.monotonic_ns()
    command = f"plan {operation}"
    try:
        scope = invocation_scope(settings, registry, product, profile, profiles_dir)
        params = command_input(param or [], input_json, input_file, after_cursor)
        result = anyio.run(plan_operation, operation, scope, params, settings.credential_helper, True, upload)
    except RuntimeFailure as error:
        result = failure_result(command, started, error)
    except Exception as error:
        result = failure_result(command, started, internal_failure(error))
    finish_command(result, output or settings.output)


def doctor(
    operation: Annotated[str, typer.Argument(help="Operation whose dependencies should be checked.")],
    network: Annotated[
        bool, typer.Option("--network", help="Execute this read-only operation, including auth.")
    ] = False,
    param: Annotated[list[str] | None, typer.Option("--param", "-p")] = None,
    input_json: Annotated[str | None, typer.Option("--input-json")] = None,
    input_file: Annotated[Path | None, typer.Option("--input-file")] = None,
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    profiles_dir: Annotated[Path | None, typer.Option("--profiles-dir")] = None,
    registry: Annotated[list[Path] | None, typer.Option("--registry")] = None,
    product: Annotated[str | None, typer.Option("--product")] = None,
    output: Annotated[str | None, typer.Option("--output")] = None,
) -> None:
    settings = Settings()
    started = time.monotonic_ns()
    command = f"doctor {operation}"
    try:
        scope = invocation_scope(settings, registry, product, profile, profiles_dir)
        params = command_input(param or [], input_json, input_file)
        definition = OperationRegistry.load(scope.registry_paths).get(operation)
        if network:
            if definition.mutating:
                raise RuntimeFailure(
                    ExitCode.BLOCKED,
                    "DOCTOR_MUTATION_BLOCKED",
                    "network doctor can only execute a registered read-only operation",
                    source="cli",
                )
            result = anyio.run(
                execute,
                operation,
                scope.profile_name,
                scope.profiles_dir,
                scope.registry_paths,
                params,
                False,
                scope.product,
                settings.credential_helper,
            )
            result.command = command
        else:
            result = anyio.run(plan_operation, operation, scope, params, settings.credential_helper, False)
    except RuntimeFailure as error:
        result = failure_result(command, started, error)
    except Exception as error:
        result = failure_result(command, started, internal_failure(error))
    finish_command(result, output or settings.output)


def checkpoint(
    operation: Annotated[str, typer.Argument(help="Registered read-only observation operation.")],
    run_dir: Annotated[Path | None, typer.Option("--run-dir", help="Save the checkpoint as scenario evidence.")] = None,
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    profiles_dir: Annotated[Path | None, typer.Option("--profiles-dir")] = None,
    registry: Annotated[list[Path] | None, typer.Option("--registry")] = None,
    product: Annotated[str | None, typer.Option("--product")] = None,
    output: Annotated[str | None, typer.Option("--output")] = None,
) -> None:
    settings = Settings()
    started = time.monotonic_ns()
    command = f"checkpoint {operation}"
    try:
        scope = invocation_scope(settings, registry, product, profile, profiles_dir)
        result = anyio.run(
            execute,
            operation,
            scope.profile_name,
            scope.profiles_dir,
            scope.registry_paths,
            {},
            False,
            scope.product,
            settings.credential_helper,
            run_dir,
            True,
        )
    except RuntimeFailure as error:
        result = failure_result(command, started, error)
    except Exception as error:
        result = failure_result(command, started, internal_failure(error))
    finish_command(result, output or settings.output)


def register(app: typer.Typer) -> None:
    app.command(help="Execute one registered operation with validated input and a stable result envelope.")(invoke)
    app.command(help="Validate exact input and show its scoped plan without credentials or network I/O.")(plan)
    app.command(help="Check selected configuration; --network explicitly probes one registered read-only operation.")(
        doctor
    )
    app.command(help="Capture partition offsets for an operation supporting observation checkpoints (network read).")(
        checkpoint
    )
