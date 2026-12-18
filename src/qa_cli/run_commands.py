"""Create and inspect private evidence journals."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated

import typer

from qa_cli.results import failure_result, finish_command, internal_failure, local_success
from qa_cli.selection import evidence_scope, invocation_scope
from qa_cli.settings import Settings
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import SQLITE_NAME, EvidenceStore, RunStore

run_app = typer.Typer(help="Create and inspect private local evidence journals.", no_args_is_help=False)


@run_app.command("init", help="Create a local evidence journal pinned to product, profile and registry content.")
def initialize_run(
    run_dir: Annotated[Path, typer.Option("--run-dir")],
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    profiles_dir: Annotated[Path | None, typer.Option("--profiles-dir")] = None,
    registry: Annotated[list[Path] | None, typer.Option("--registry")] = None,
    product: Annotated[str | None, typer.Option("--product")] = None,
    output: Annotated[str | None, typer.Option("--output")] = None,
) -> None:
    settings = Settings()
    started = time.monotonic_ns()
    try:
        scope = invocation_scope(settings, registry, product, profile, profiles_dir)
        manifest = RunStore(run_dir).initialize(evidence_scope(scope))
        result = local_success("run init", started, manifest.model_dump(mode="json"))
    except RuntimeFailure as error:
        result = failure_result("run init", started, error)
    except Exception as error:
        result = failure_result("run init", started, internal_failure(error))
    finish_command(result, output or settings.output)


@run_app.command("show", help="Restore saved inputs, outcomes and pending attempts without credentials or network.")
def show_run(
    run_dir: Annotated[Path, typer.Option("--run-dir")],
    full: Annotated[bool, typer.Option("--full", help="Include complete saved command results.")] = False,
    output: Annotated[str | None, typer.Option("--output")] = None,
) -> None:
    started = time.monotonic_ns()
    try:
        store: EvidenceStore
        if (run_dir.expanduser() / SQLITE_NAME).exists():
            # Inspect a task journal selected by its owner. Never create or
            # migrate a database as part of recovery.
            from qa_runtime.adapters.sqlite_evidence import SQLiteStore

            store = SQLiteStore(run_dir)
        else:
            store = RunStore(run_dir)
        manifest = store.manifest()
        oversized: list[str] = []
        records = store.records(oversized_attempts=oversized)
        steps = [
            record.payload()
            if full
            else {
                "attempt_id": record.attempt_id,
                **({"omitted": record.omitted} if record.omitted else {}),
                "operation_id": record.operation_id,
                "input": record.input,
                **({"requested_input": record.requested_input} if record.requested_input is not None else {}),
                "started_at": record.started_at.isoformat(),
                "status": record.result.status if record.result is not None else "pending",
                "run_id": record.result.run_id if record.result is not None else None,
                "error": record.result.error.model_dump(exclude_none=True)
                if record.result is not None and record.result.error is not None
                else None,
                "evidence": store.reference(record.attempt_id),
            }
            for record in records
        ]
        result = local_success(
            "run show",
            started,
            {
                "manifest": manifest.model_dump(mode="json"),
                "attempts": steps,
                **({"oversized_attempts": oversized} if oversized else {}),
                "pending_count": sum(record.result is None for record in records),
                "pending_rule": "A pending attempt has unknown outcome; observe state before considering any retry.",
            },
        )
    except RuntimeFailure as error:
        result = failure_result("run show", started, error)
    except Exception as error:
        result = failure_result("run show", started, internal_failure(error))
    finish_command(result, output or Settings().output)
