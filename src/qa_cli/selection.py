"""Resolve the selected product, registry, profile and journal scope."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from qa_cli.settings import Settings
from qa_runtime import plugins
from qa_runtime.evidence import EvidenceScope, content_digest
from qa_runtime.models import Profile
from qa_runtime.profile import ProfileLoader
from qa_runtime.registry import OperationRegistry


@dataclass(frozen=True)
class InvocationScope:
    product: str
    registry_paths: tuple[Path, ...]
    profiles_dir: Path
    profile_name: str

    def argv(self) -> list[str]:
        arguments = [
            "--profile",
            self.profile_name,
            "--profiles-dir",
            str(self.profiles_dir.expanduser().absolute()),
            "--product",
            self.product,
        ]
        for path in self.registry_paths:
            arguments.extend(["--registry", str(path.expanduser().absolute())])
        return arguments


def selected_registries(
    settings: Settings,
    overrides: list[Path] | None,
    product: str | None = None,
) -> tuple[Path, ...]:
    if overrides:
        return tuple(overrides)
    if settings.registry_path is not None:
        return (settings.registry_path,)
    return (plugins.product_plugin_for(plugins.select_product(product or settings.product)).registry_path,)


def invocation_scope(
    settings: Settings,
    registry: list[Path] | None,
    product: str | None,
    profile: str | None,
    profiles_dir: Path | None,
) -> InvocationScope:
    return InvocationScope(
        product=plugins.select_product(product or settings.product),
        registry_paths=selected_registries(settings, registry, product),
        profiles_dir=profiles_dir or settings.profiles_dir,
        profile_name=profile or settings.profile,
    )


def evidence_scope(scope: InvocationScope) -> EvidenceScope:
    profile = ProfileLoader(scope.profiles_dir).load(scope.profile_name)
    registry = OperationRegistry.load(scope.registry_paths)
    return loaded_evidence_scope(scope.product, scope.profile_name, profile, registry)


def loaded_evidence_scope(
    product: str, profile_name: str, profile: Profile, registry: OperationRegistry
) -> EvidenceScope:
    document = profile.model_dump(mode="json", by_alias=True)
    if profile.credentials is None:
        # Omit absent credential configuration from the profile digest.
        document.pop("credentials", None)
    return EvidenceScope(
        product=product,
        profile=profile_name,
        profile_digest=content_digest(document),
        registry_digest=content_digest(
            {
                "operations": [operation.model_dump(mode="json", by_alias=True) for operation in registry.operations()],
                "codecs": {
                    name: codec.model_dump(mode="json", by_alias=True)
                    for name, codec in sorted(registry.codecs().items())
                },
            }
        )
        if registry.codecs()
        else content_digest([operation.model_dump(mode="json", by_alias=True) for operation in registry.operations()]),
    )
