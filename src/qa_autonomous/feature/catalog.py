"""Resolve capabilities and create isolated read-only declarations from pinned contracts."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated

from pydantic import Field

from qa_autonomous.sdk.design import Binding, Design, Fingerprint, Gap
from qa_autonomous.sdk.messages import Id, Message, Operation, digest, rejected
from qa_runtime.errors import RuntimeFailure
from qa_runtime.models import OperationDefinition, RegistryDocument
from qa_runtime.openapi_import import compile_read
from qa_runtime.registry import OperationRegistry


class ReadPermit(Message):
    capability: Id
    operation: Operation
    source_sha256: Fingerprint
    service: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
    path: Annotated[str, Field(max_length=250)]
    parameters: tuple[Id, ...]


@dataclass(frozen=True)
class Inventory:
    available: tuple[Binding, ...]
    generated: tuple[OperationDefinition, ...]
    gaps: tuple[Gap, ...]

    def resolve(self, capability: str) -> Binding:
        entries = [b for b in self.available if b.capability == capability]
        if len(entries) != 1:
            raise rejected("MISSING_CAPABILITY")
        return entries[0]


def generate(permit: ReadPermit, raw: bytes) -> OperationDefinition:
    if (
        hashlib.sha256(raw).hexdigest() != permit.source_sha256
        or not re.fullmatch(r"(/[A-Za-z0-9_-]+|/\{[a-zA-Z][a-zA-Z0-9_-]*\})+", permit.path)
        or len(permit.parameters) != len(set(permit.parameters))
    ):
        raise rejected("CONTRACT_SCOPE")
    op = compile_read(raw, permit.service, permit.operation, permit.path)
    if set(op.parameters) != set(permit.parameters) or any(
        p.location not in ("path", "query") or not p.required for p in op.parameters.values()
    ):
        raise rejected("CONTRACT_SCOPE")
    return op


def discover(
    design: Design,
    registry: tuple[OperationDefinition, ...],
    pins: tuple[Binding, ...],
    permits: tuple[ReadPermit, ...],
    contracts: Mapping[str, bytes],
    *,
    required: tuple[str, ...] = (),
) -> Inventory:
    """Only trusted host pins and permits can make a proposal executable."""
    existing = {op.id: op for op in registry}
    if len(existing) != len(registry):
        raise rejected("AMBIGUOUS_CATALOG")
    trusted = {p.capability: p for p in (*pins, *permits)}
    if len(trusted) != len(pins) + len(permits):
        raise rejected("AMBIGUOUS_CAPABILITY")
    needs = {c for case in design.proposal.cases for c in case.capabilities} | set(required)
    bindings: list[Binding] = []
    generated: list[OperationDefinition] = []
    gaps: list[Gap] = []
    for capability in sorted(needs):
        selected = trusted.get(capability)
        if selected is None:
            gaps.append(Gap(reason="unknown_capability", ref=capability))
            continue
        op = existing.get(selected.operation)
        if isinstance(selected, Binding):
            if op is None or digest(op) != selected.definition_sha256:
                gaps.append(Gap(reason="stale_binding", ref=capability))
            else:
                bindings.append(selected)
            continue
        if op is not None:
            gaps.append(Gap(reason="catalog_collision", ref=capability))
            continue
        try:
            op = generate(selected, contracts[selected.source_sha256])
        except (KeyError, RuntimeFailure):
            gaps.append(Gap(reason="needs_authoring", ref=capability))
            continue
        generated.append(op)
        existing[op.id] = op
        bindings.append(Binding(capability=capability, operation=op.id, definition_sha256=digest(op)))
    OperationRegistry(
        RegistryDocument(apiVersion="qa.runtime/v1", kind="OperationRegistry", operations=list(existing.values()))
    )
    return Inventory(tuple(bindings), tuple(generated), tuple(gaps))
