"""Compose the selected product and delegate operation lifetimes to the shared runtime."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from qa_cli.selection import InvocationScope, loaded_evidence_scope
from qa_cli.settings import Settings
from qa_cli.uploads import add_uploads
from qa_runtime import plugins
from qa_runtime.adapters.credential_helper import SubprocessCredentialSource, UnavailableCredentialSource
from qa_runtime.adapters.environment import EnvironmentCredentialSource
from qa_runtime.adapters.vault import VaultCliCredentialSource
from qa_runtime.bootstrap import build_runtime
from qa_runtime.bootstrap import scope_profile as _scope_profile
from qa_runtime.contracts import CommandResult, ExitCode
from qa_runtime.credential_config import EnvironmentCredentialConfig, VaultCredentialConfig
from qa_runtime.engine import QaRuntime
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import EvidenceScope
from qa_runtime.execution import close_with_warning, execute_operation
from qa_runtime.models import Profile
from qa_runtime.profile import ProfileLoader
from qa_runtime.registry import OperationRegistry


@dataclass(frozen=True)
class AssembledRuntime:
    runtime: QaRuntime
    profile: Profile
    registry: OperationRegistry
    evidence_scope: EvidenceScope

    async def bind_uploads(self, operation: str, params: dict[str, Any], uploads: list[str] | None) -> None:
        if uploads:
            try:
                add_uploads(self.registry.get(operation), params, uploads)
            except Exception:
                await close_with_warning(self.runtime.aclose, None)
                raise


def _credential_source(credential_helper: Path | None):
    if credential_helper is not None:
        return SubprocessCredentialSource(credential_helper)
    return UnavailableCredentialSource()


def vault_credential_source(config: VaultCredentialConfig, helper: Path | None, executable: Path):
    if helper is not None:
        raise RuntimeFailure(
            ExitCode.INVALID_INPUT,
            "CREDENTIAL_SOURCE_CONFLICT",
            "remove QA_CLI_CREDENTIAL_HELPER when the profile selects Vault",
            source="credentials",
        )
    return VaultCliCredentialSource(config, executable=executable)


async def _assemble_runtime(
    profile_name: str,
    profiles_dir: Path,
    registry_paths: tuple[Path, ...],
    product: str,
    credential_helper: Path | None,
    operation_ids: tuple[str, ...] | None = None,
) -> AssembledRuntime:
    plugin = plugins.product_plugin_for(product)
    profile = ProfileLoader(profiles_dir).load(profile_name)
    registry = OperationRegistry.load(registry_paths)
    evidence_scope = loaded_evidence_scope(product, profile_name, profile, registry)
    if profile.credentials is None:
        credentials = _credential_source(credential_helper)
    elif isinstance(profile.credentials, EnvironmentCredentialConfig):
        if credential_helper is not None:
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "CREDENTIAL_SOURCE_CONFLICT",
                "Remove the credential helper when the profile selects environment credentials",
                source="credentials",
            )
        credentials = EnvironmentCredentialSource(profile.credentials)
    else:
        credentials = vault_credential_source(profile.credentials, credential_helper, Settings().vault_executable)
    runtime = await build_runtime(plugin, profile, registry, credentials, operation_ids=operation_ids)
    return AssembledRuntime(runtime, _scope_profile(profile, registry, operation_ids), registry, evidence_scope)


async def execute(
    operation: str,
    profile_name: str,
    profiles_dir: Path,
    registry_paths: tuple[Path, ...],
    params: dict[str, Any],
    allow_mutation: bool,
    product: str,
    credential_helper: Path | None,
    run_dir: Path | None = None,
    capture_only: bool = False,
    uploads: list[str] | None = None,
) -> CommandResult:
    assembled = await _assemble_runtime(
        profile_name,
        profiles_dir,
        registry_paths,
        product,
        credential_helper,
        operation_ids=(operation,),
    )
    await assembled.bind_uploads(operation, params, uploads)
    return await execute_operation(
        assembled.runtime,
        assembled.registry.get(operation),
        params,
        mode="checkpoint" if capture_only else "invoke",
        allow_mutation=allow_mutation,
        run=(run_dir, assembled.evidence_scope) if run_dir is not None else None,
    )


async def plan_operation(
    operation: str,
    scope: InvocationScope,
    params: dict[str, Any],
    credential_helper: Path | None,
    validate_input: bool = True,
    uploads: list[str] | None = None,
) -> CommandResult:
    assembled = await _assemble_runtime(
        scope.profile_name,
        scope.profiles_dir,
        scope.registry_paths,
        scope.product,
        credential_helper,
        operation_ids=(operation,),
    )
    await assembled.bind_uploads(operation, params, uploads)
    definition = assembled.registry.get(operation)
    return await execute_operation(
        assembled.runtime,
        definition,
        params,
        mode="plan" if validate_input else "doctor",
        plan_details={
            "configuration_valid": True,
            "scope": assembled.evidence_scope.model_dump(mode="json"),
            "input": None,
            "config": definition.config,
            "contractRef": definition.contract_ref.model_dump(mode="json", by_alias=True)
            if definition.contract_ref is not None
            else None,
            "safety": {
                "mutating": definition.mutating,
                "requiredFlag": "--allow-mutation" if definition.mutating else None,
                "requiredEnvironment": "qa" if definition.mutating else None,
            },
        },
    )


async def validate_configuration(
    profile_name: str,
    profiles_dir: Path,
    registry_paths: tuple[Path, ...],
    product: str,
    credential_helper: Path | None,
):
    assembled = await _assemble_runtime(
        profile_name,
        profiles_dir,
        registry_paths,
        product,
        credential_helper,
    )
    await assembled.runtime.aclose()
    return assembled.profile
