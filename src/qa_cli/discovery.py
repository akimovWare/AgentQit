"""Shared filter options for the workspace and product lists."""

from typing import Annotated

import typer

MutationOption = Annotated[
    bool | None, typer.Option("--mutating/--read-only", help="Filter by mutation safety marker.")
]
AdmissionOption = Annotated[list[str] | None, typer.Option("--admission", help="Filter by admission; repeatable.")]
KindOption = Annotated[list[str] | None, typer.Option("--kind", help="Filter by operation handler kind; repeatable.")]
ServiceOption = Annotated[
    list[str] | None, typer.Option("--service", help="Filter HTTP operations by config.service; repeatable.")
]
