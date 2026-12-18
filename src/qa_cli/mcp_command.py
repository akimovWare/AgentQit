"""Start the stdio MCP server only when requested by the CLI."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer


def serve_mcp(
    workspace: Annotated[Path, typer.Option("--workspace")],
    allow_mutation: Annotated[bool, typer.Option("--allow-mutation")] = False,
) -> None:
    """Run the local MCP interface over stdio; stdout is reserved for the protocol."""
    try:
        from qa_mcp.server import create_server

        create_server(workspace, mutations_allowed=allow_mutation).run(transport="stdio")
    except ImportError:
        print("AgentQit dependencies are incomplete; reinstall the package", file=sys.stderr)
        raise typer.Exit(2) from None
    except Exception:
        print("AgentQit MCP startup failed; validate the workspace with the CLI", file=sys.stderr)
        raise typer.Exit(2) from None
