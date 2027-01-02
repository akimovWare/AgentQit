"""Compose the qa command tree and launch Typer."""

from __future__ import annotations

from typing import Annotated

import typer

from qa_cli.auth_commands import auth_app
from qa_cli.auto_commands import auto_app
from qa_cli.browser_commands import browser_app
from qa_cli.config_commands import config_app
from qa_cli.guide_commands import register as register_guides
from qa_cli.invocation_commands import register as register_invocations
from qa_cli.mcp_command import serve_mcp
from qa_cli.parsing import StructuredTyperGroup
from qa_cli.product_commands import product_app
from qa_cli.registry_commands import registry_app
from qa_cli.run_commands import run_app
from qa_cli.work_commands import work_app
from qa_cli.workspace_commands import workspace_app
from qa_runtime.version import VERSION

app = typer.Typer(
    name="qa",
    cls=StructuredTyperGroup,
    help="AgentQit QA runtime. Start with 'qa guide --output json'.",
    add_completion=False,
    no_args_is_help=False,
)
app.add_typer(registry_app, name="registry")
app.add_typer(config_app, name="config")
app.add_typer(product_app, name="product")
app.add_typer(run_app, name="run")
app.add_typer(auto_app, name="auto")
app.add_typer(work_app, name="work")
app.add_typer(auth_app, name="auth")
app.add_typer(workspace_app, name="workspace")
app.add_typer(browser_app, name="browser")


def _show_version(value: bool) -> None:
    if value:
        typer.echo(f"AgentQit {VERSION}")
        raise typer.Exit()


@app.callback()
def root(
    version: Annotated[
        bool, typer.Option("--version", callback=_show_version, is_eager=True, help="Show the installed version.")
    ] = False,
) -> None:
    """Expose runtime capabilities through stable shell commands."""


app.command("mcp")(serve_mcp)
register_guides(app)
register_invocations(app)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
