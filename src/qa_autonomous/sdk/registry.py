"""Check installed distribution metadata against a host-supplied inventory before import."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from qa_autonomous.sdk.messages import Id, Manifest, Message, Role, digest, rejected

GROUP = "qa_autonomous.providers"


class Pin(Message):
    provider: Id
    role: Role
    distribution: Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")]
    version: Annotated[str, Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")]
    transport: Literal["python", "bridge"]
    entry: Annotated[str, Field(pattern=r"^[a-zA-Z_]\w*(?:\.\w+)*:[a-zA-Z_]\w*$")]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def fingerprint(dist: metadata.Distribution) -> str:
    """Hash the installed code and resources. A trusted build process records the expected value."""
    root = Path(dist.locate_file("")).resolve()
    inventory = {}
    for item in dist.files or ():
        if item.suffix == ".pyc" or "__pycache__" in item.parts:
            continue
        if any(part.endswith(".dist-info") for part in item.parts):
            continue
        target = Path(dist.locate_file(item))
        if not target.resolve().is_relative_to(root) or target.is_symlink() or str(item) in inventory:
            raise rejected("UNSAFE_PROVIDER_FILE")
        inventory[str(item)] = hashlib.sha256(target.read_bytes()).hexdigest()
    if not inventory:
        raise rejected("PROVIDER_INVENTORY_MISSING")
    return digest(inventory)


@dataclass(frozen=True)
class Verified:
    manifest: Manifest
    pin: Pin

    def create(self, service: Any) -> Any:
        # Recheck on each use. Never cache a loader across package upgrades.
        checked, point = _inspect(self.pin)
        if checked != self.manifest:
            raise rejected("PROVIDER_CHANGED")
        return point.load()(service)


def _inspect(pin: Pin) -> tuple[Manifest, metadata.EntryPoint]:
    points = tuple(metadata.entry_points(group=GROUP, name=pin.provider))
    if len(points) != 1:
        raise rejected(
            "PROVIDER_AMBIGUOUS" if points else "PROVIDER_MISSING",
            f"Expected one installed {pin.role} provider named '{pin.provider}'.",
        )
    point = points[0]
    dist = point.dist
    if dist is None or (dist.name, dist.version, point.value) != (pin.distribution, pin.version, pin.entry):
        raise rejected("PROVIDER_UNTRUSTED")
    path = f"qa_autonomous_providers/{pin.provider}.json"
    try:
        if path not in {str(file) for file in dist.files or ()} or fingerprint(dist) != pin.sha256:
            raise rejected("PROVIDER_UNTRUSTED")
        raw = Path(dist.locate_file(path)).read_bytes()
        manifest = Manifest.model_validate_json(raw)
    except (OSError, ValidationError):
        raise rejected("PROVIDER_INVALID") from None
    if (manifest.provider, manifest.role, manifest.version, manifest.transport) != (
        pin.provider,
        pin.role,
        pin.version,
        pin.transport,
    ):
        raise rejected("PROVIDER_INCOMPATIBLE")
    return manifest, point


def inspect_provider(pin: Pin) -> Verified:
    return Verified(_inspect(pin)[0], pin)
