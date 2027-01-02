"""Read the operator-selected project board through the same API as Python clients."""

import asyncio
import os
import time
from pathlib import Path
from typing import Annotated

import typer

from qa_cli.results import failure_result, finish_command, internal_failure, local_success
from qa_cli.settings import Settings
from qa_runtime.adapters.board import Board
from qa_runtime.errors import RuntimeFailure
from qa_runtime.work import blocked

work_app = typer.Typer(help="Inspect the local project board and its event stream.")
Output = Annotated[str | None, typer.Option("--output")]
Limit = Annotated[int, typer.Option("--limit", min=1, max=200)]
After = Annotated[str, typer.Option("--after", help="Last event cursor or start.")]


def _read(name, operation, output):
    async def read():
        path = os.getenv("QA_CLI_WORK_STORE")
        project = os.getenv("QA_CLI_WORK_PROJECT")
        if not path or not project:
            raise blocked("BOARD_NOT_CONFIGURED")
        board = Board(Path(path), project=project)
        try:
            view = await operation(board)
            return view.model_dump(mode="json", exclude_none=True)
        finally:
            await board.aclose()

    command = "work " + name
    started = time.monotonic_ns()
    try:
        result = local_success(command, started, asyncio.run(read()))
    except RuntimeFailure as error:
        result = failure_result(command, started, error)
    except Exception as error:
        result = failure_result(command, started, internal_failure(error))
    finish_command(result, output or Settings().output)


@work_app.command()
def board(limit: Limit = 50, after_request: str | None = None, at: str | None = None, output: Output = None) -> None:
    """List work. Continue a page with --after-request and the original cursor in --at."""
    _read("board", lambda client: client.snapshot(limit=limit, after_request=after_request, at=at), output)


@work_app.command()
def show(request_id: str, output: Output = None) -> None:
    """Show a task, its dependencies and remaining work."""
    _read("show", lambda client: client.task(request_id), output)


@work_app.command()
def events(after: After = "start", limit: Limit = 50, output: Output = None) -> None:
    """Read changes after a project cursor."""
    _read("events", lambda client: client.events(after=after, limit=limit), output)


@work_app.command()
def history(request_id: str, after: After = "start", limit: Limit = 50, output: Output = None) -> None:
    """Read a single task's history."""
    _read("history", lambda client: client.events(request_id=request_id, after=after, limit=limit), output)
