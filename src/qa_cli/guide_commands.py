"""Show task guidance and nonsecret invocation context."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from qa_cli.guides import evidence_workflow, guide_payload, invocation_hint, related_guides, task_workflow
from qa_cli.results import failure_result, finish_command, internal_failure
from qa_cli.selection import invocation_scope
from qa_cli.settings import Settings
from qa_runtime import plugins
from qa_runtime.contracts import CommandResult, ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.profile import ProfileLoader
from qa_runtime.registry import OperationRegistry
from qa_runtime.security import SecretRedactor


def guide(
    scenario: Annotated[
        str | None,
        typer.Argument(help="Optional guide id declared by the selected product."),
    ] = None,
    product: Annotated[str | None, typer.Option("--product", help="Installed product package name.")] = None,
    output: Annotated[str | None, typer.Option("--output", help="json or human.")] = None,
) -> None:
    settings = Settings()
    selected_output = output or settings.output
    if selected_output not in {"json", "human"}:
        raise typer.BadParameter("must be 'json' or 'human'", param_hint="--output")
    started = time.monotonic_ns()
    started_at = datetime.now(UTC)
    command = f"guide {scenario}" if scenario else "guide"
    try:
        selected_product = product or settings.product
        plugin = (
            plugins.product_plugin_for(plugins.select_product(selected_product))
            if selected_product or len(plugins.installed_product_ids()) == 1 or scenario is not None
            else None
        )
        if scenario is None:
            payload = guide_payload(plugin, settings)
        else:
            selected_guide = plugin.guide(scenario)
            if selected_guide is None:
                available = ", ".join(sorted(guide.id for guide in plugin.guides)) or "<none>"
                raise RuntimeFailure(
                    ExitCode.INVALID_INPUT,
                    "UNKNOWN_GUIDE",
                    f"product '{plugin.product_id}' has no guide '{scenario}'; available: {available}",
                    source="plugins",
                )
            payload = {
                **selected_guide.payload,
                "id": selected_guide.id,
                "purpose": selected_guide.purpose,
                "operationIds": list(selected_guide.operation_ids),
                "taskWorkflow": task_workflow(),
                "evidenceWorkflow": evidence_workflow(plugin, settings),
            }
        result = CommandResult.success(
            command=command,
            run_id=f"run_{uuid.uuid4().hex}",
            environment="local",
            started_at=started_at,
            finished_at=datetime.now(UTC),
            duration_ms=max(0, (time.monotonic_ns() - started) // 1_000_000),
            result=payload,
        )
    except RuntimeFailure as error:
        result = failure_result(command, started, error)
    except Exception as error:
        result = failure_result(command, started, internal_failure(error))
    finish_command(result, selected_output)


def context(
    operation: Annotated[
        str | None,
        typer.Argument(help="Optional registry operation id whose effective input should be explained."),
    ] = None,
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
    if selected_output not in {"json", "human"}:
        raise typer.BadParameter("must be 'json' or 'human'", param_hint="--output")
    command = f"context {operation}" if operation else "context"
    started = time.monotonic_ns()
    started_at = datetime.now(UTC)
    try:
        scope = invocation_scope(settings, registry, product, profile, profiles_dir)
        loaded_profile = ProfileLoader(scope.profiles_dir).load(scope.profile_name)
        payload: dict[str, Any] = {
            "profile": scope.profile_name,
            "environment": loaded_profile.environment,
            "defaults": SecretRedactor().redact(loaded_profile.defaults),
        }
        if operation is not None:
            loaded_registry = OperationRegistry.load(scope.registry_paths)
            definition = loaded_registry.get(operation)
            payload["operation"] = {
                "id": definition.id,
                "purpose": definition.purpose,
                "invocation": invocation_hint(definition, loaded_profile, scope=scope),
                "guides": related_guides(scope.product, operation),
            }
        result = CommandResult.success(
            command=command,
            run_id=f"run_{uuid.uuid4().hex}",
            environment=loaded_profile.environment,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            duration_ms=max(0, (time.monotonic_ns() - started) // 1_000_000),
            result=payload,
        )
    except RuntimeFailure as error:
        result = failure_result(command, started, error)
    except Exception as error:
        result = failure_result(command, started, internal_failure(error))
    finish_command(result, selected_output)


def register(app: typer.Typer) -> None:
    app.command(
        help="Explain the requirements/change investigation workflow or business context for a product process."
    )(guide)
    app.command(help="Show non-secret profile defaults and effective caller input for an optional operation.")(context)
