"""Inspect, initialize and validate a product profile."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import anyio
import typer

from qa_cli.execution import validate_configuration
from qa_cli.results import failure_result, finish_command, internal_failure, local_success
from qa_cli.selection import invocation_scope, selected_registries
from qa_cli.settings import Settings
from qa_runtime import plugins
from qa_runtime.contracts import CommandResult
from qa_runtime.errors import RuntimeFailure
from qa_runtime.onboarding import build_setup_plan, write_profile
from qa_runtime.profile import ProfileLoader
from qa_runtime.registry import OperationRegistry
from qa_runtime.security import SecretRedactor

config_app = typer.Typer(
    help="Create a minimal profile, explain requirements, or validate configuration.", no_args_is_help=False
)


@config_app.command("requirements", help="Explain selected dependencies without a profile, credentials or network.")
def config_requirements(
    operation: Annotated[
        list[str], typer.Option("--operation", help="Operation id; repeat for a set of capabilities.")
    ],
    profile: Annotated[
        str | None, typer.Option("--profile", help="Inspect an existing profile instead of the template.")
    ] = None,
    template: Annotated[
        Path | None, typer.Option("--template", help="Trusted non-secret team profile template.")
    ] = None,
    profiles_dir: Annotated[Path | None, typer.Option("--profiles-dir")] = None,
    registry: Annotated[list[Path] | None, typer.Option("--registry")] = None,
    product: Annotated[str | None, typer.Option("--product")] = None,
    output: Annotated[str | None, typer.Option("--output")] = None,
) -> None:
    settings = Settings()
    started = time.monotonic_ns()
    try:
        scope = invocation_scope(settings, registry, product, profile, profiles_dir)
        loaded_profile = ProfileLoader(scope.profiles_dir).load(profile) if profile is not None else None
        setup_plan = build_setup_plan(
            plugins.product_plugin_for(scope.product),
            OperationRegistry.load(scope.registry_paths),
            operation,
            profile=loaded_profile,
            template=template,
        )
        payload = {
            **setup_plan.requirements,
            "profileTemplate": setup_plan.profile.model_dump(mode="json", by_alias=True, exclude_defaults=True),
        }
        if setup_plan.profile.credentials is not None:
            # Expose nonsecret provider metadata separately from credential values.
            payload["profileTemplate"].pop("credentials", None)
            payload["credentialConfiguration"] = setup_plan.profile.credentials.model_dump(
                mode="json", by_alias=True, exclude_none=True, exclude={"bindings"}
            )
        result = local_success("config requirements", started, SecretRedactor().redact(payload))
    except RuntimeFailure as error:
        result = failure_result("config requirements", started, error)
    except Exception as error:
        result = failure_result("config requirements", started, internal_failure(error))
    finish_command(result, output or settings.output)


@config_app.command("init", help="Create a minimal non-secret profile for selected operations; never overwrite.")
def initialize_config(
    operation: Annotated[list[str], typer.Option("--operation", help="Operation id; repeat to combine dependencies.")],
    profile: Annotated[str | None, typer.Option("--profile", help="New profile name.")] = None,
    template: Annotated[
        Path | None, typer.Option("--template", help="Trusted non-secret team profile template.")
    ] = None,
    profiles_dir: Annotated[Path | None, typer.Option("--profiles-dir")] = None,
    registry: Annotated[list[Path] | None, typer.Option("--registry")] = None,
    product: Annotated[str | None, typer.Option("--product")] = None,
    output: Annotated[str | None, typer.Option("--output")] = None,
) -> None:
    settings = Settings()
    started = time.monotonic_ns()
    try:
        scope = invocation_scope(settings, registry, product, profile, profiles_dir)
        setup_plan = build_setup_plan(
            plugins.product_plugin_for(scope.product),
            OperationRegistry.load(scope.registry_paths),
            operation,
            template=template,
        )
        path = write_profile(setup_plan, scope.profiles_dir, scope.profile_name)
        result = local_success(
            "config init",
            started,
            {
                "profile": scope.profile_name,
                "path": str(path.absolute()),
                "requirements": setup_plan.requirements,
                "nextSteps": [
                    "Verify templateFields, replace example values if present, and supply the credential references.",
                    "Provide callerRequired values from the task or an explicitly selected QA fixture.",
                    "Run doctor for each selected operation, then plan its exact input before authorized QA use.",
                ],
                "doctorArgv": [["qa", "doctor", identifier, *scope.argv()] for identifier in dict.fromkeys(operation)],
            },
        )
    except RuntimeFailure as error:
        result = failure_result("config init", started, error)
    except Exception as error:
        result = failure_result("config init", started, internal_failure(error))
    finish_command(result, output or settings.output)


@config_app.command("validate", help="Compile the full registry against a profile without network I/O.")
def validate_config(
    profile: Annotated[str | None, typer.Option("--profile", help="Profile name under the profiles directory.")] = None,
    profiles_dir: Annotated[Path | None, typer.Option("--profiles-dir", help="Override the profile directory.")] = None,
    registry: Annotated[
        list[Path] | None,
        typer.Option("--registry", help="Registry YAML file or directory; repeatable."),
    ] = None,
    product: Annotated[str | None, typer.Option("--product", help="Installed product package name.")] = None,
    output: Annotated[str | None, typer.Option("--output", help="json or human.")] = None,
) -> None:
    settings = Settings()
    selected_output = output or settings.output
    selected_profile = profile or settings.profile
    started = time.monotonic_ns()
    started_at = datetime.now(UTC)
    try:
        selected_product = plugins.select_product(product or settings.product)
        loaded = anyio.run(
            validate_configuration,
            selected_profile,
            profiles_dir or settings.profiles_dir,
            selected_registries(settings, registry, product),
            selected_product,
            settings.credential_helper,
        )
        result = CommandResult.success(
            command="config validate",
            run_id=f"run_{uuid.uuid4().hex}",
            environment=loaded.environment,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            duration_ms=max(0, (time.monotonic_ns() - started) // 1_000_000),
            result={"profile": selected_profile, "valid": True},
        )
    except RuntimeFailure as error:
        result = failure_result("config validate", started, error)
    except Exception as error:
        result = failure_result("config validate", started, internal_failure(error))
    finish_command(result, selected_output)
