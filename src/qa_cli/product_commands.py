"""Create and inspect installed product packages and local drafts."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated

import typer

from qa_cli.openapi_import import import_openapi
from qa_cli.product_scaffold import create_product_scaffold
from qa_cli.results import failure_result, finish_command, internal_failure, local_success
from qa_cli.settings import Settings
from qa_runtime import plugins
from qa_runtime.authoring import validate_product_authoring
from qa_runtime.errors import RuntimeFailure

product_app = typer.Typer(help="Create and validate product packages from local contracts.", no_args_is_help=False)


@product_app.command("init", help="Create an installable empty product package with authoring rules and offline tests.")
def initialize_product(
    product_id: Annotated[str, typer.Argument(help="New lowercase product identifier.")],
    directory: Annotated[Path, typer.Option("--directory", help="New directory; must not already exist.")],
    output: Annotated[str | None, typer.Option("--output")] = None,
) -> None:
    started = time.monotonic_ns()
    try:
        result = local_success("product init", started, create_product_scaffold(directory, product_id))
    except RuntimeFailure as error:
        result = failure_result("product init", started, error)
    except Exception as error:
        result = failure_result("product init", started, internal_failure(error))
    finish_command(result, output or Settings().output)


@product_app.command("list", help="List installed product names without importing their providers.")
def list_products(output: Annotated[str | None, typer.Option("--output")] = None) -> None:
    started = time.monotonic_ns()
    try:
        result = local_success("product list", started, {"products": plugins.installed_product_ids()})
    except Exception as error:
        result = failure_result("product list", started, internal_failure(error))
    finish_command(result, output or Settings().output)


@product_app.command("import-openapi", help="Generate reviewable read-only drafts from a local OpenAPI contract.")
def import_product_openapi(
    source: Annotated[Path, typer.Option("--source", help="Local OpenAPI YAML or JSON; no network fetching.")],
    directory: Annotated[Path, typer.Option("--directory", help="New directory for drafts and the import report.")],
    service: Annotated[
        str, typer.Option("--service", help="Logical HTTP service reference for the generated operations.")
    ],
    contract_root: Annotated[
        Path | None,
        typer.Option("--contract-root", help="Allow local file references only inside this trusted directory."),
    ] = None,
    output: Annotated[str | None, typer.Option("--output")] = None,
) -> None:
    started = time.monotonic_ns()
    try:
        result = local_success(
            "product import-openapi", started, import_openapi(source, directory, service, contract_root=contract_root)
        )
    except RuntimeFailure as error:
        result = failure_result("product import-openapi", started, error)
    except Exception as error:
        result = failure_result("product import-openapi", started, internal_failure(error))
    finish_command(result, output or Settings().output)


@product_app.command("validate", help="Apply the opt-in authoring policy for new products; does not compile or invoke.")
def validate_product(
    product: Annotated[str | None, typer.Option("--product")] = None,
    output: Annotated[str | None, typer.Option("--output")] = None,
) -> None:
    settings = Settings()
    started = time.monotonic_ns()
    try:
        registry = validate_product_authoring(
            plugins.product_plugin_for(plugins.select_product(product or settings.product))
        )
        result = local_success(
            "product validate",
            started,
            {"valid": True, "operations": registry.ids(), "configurationCompiled": False, "networkChecked": False},
        )
    except RuntimeFailure as error:
        result = failure_result("product validate", started, error)
    except Exception as error:
        result = failure_result("product validate", started, internal_failure(error))
    finish_command(result, output or settings.output)
