"""Explicit credential provider login."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated

import anyio
import typer

from qa_cli.execution import vault_credential_source
from qa_cli.results import failure_result, finish_command, internal_failure, local_success
from qa_cli.settings import Settings
from qa_runtime.adapters.vault_auth import login_oidc
from qa_runtime.contracts import ExitCode
from qa_runtime.credential_config import VaultCredentialConfig
from qa_runtime.errors import RuntimeFailure
from qa_runtime.profile import ProfileLoader

auth_app = typer.Typer(help="Explicit local login to the credential provider.", no_args_is_help=False)


@auth_app.command("login", help="Open a browser for Vault OIDC login; store the session with Vault's token helper.")
def auth_login(
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    profiles_dir: Annotated[Path | None, typer.Option("--profiles-dir")] = None,
    timeout_seconds: Annotated[float, typer.Option("--timeout-seconds", min=1, max=120)] = 120,
    output: Annotated[str | None, typer.Option("--output")] = None,
) -> None:
    settings = Settings()
    started = time.monotonic_ns()
    try:
        selected_profile = profile or settings.profile
        loaded = ProfileLoader(profiles_dir or settings.profiles_dir).load(selected_profile)
        if not isinstance(loaded.credentials, VaultCredentialConfig):
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "VAULT_NOT_CONFIGURED",
                "the selected profile must configure credentials.provider as vault-cli",
                source="credentials",
            )
        vault_credential_source(loaded.credentials, settings.credential_helper, settings.vault_executable)
        anyio.run(login_oidc, loaded.credentials, settings.vault_executable, timeout_seconds)
        result = local_success(
            "auth login",
            started,
            {"profile": selected_profile, "provider": "vault-cli", "authenticated": True, "credentialsChecked": False},
            loaded.environment,
        )
    except RuntimeFailure as error:
        result = failure_result("auth login", started, error)
    except Exception as error:
        result = failure_result("auth login", started, internal_failure(error))
    finish_command(result, output or settings.output)
