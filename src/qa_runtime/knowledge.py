"""Declarative product references. Only the plugin selects files and indexes their contents."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.registry import OperationRegistry


def _distinct(values: tuple[str, ...]) -> tuple[str, ...]:
    if len(set(values)) != len(values):
        raise ValueError("Duplicate reference")
    return values


type Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
type References = Annotated[tuple[Id, ...], Field(min_length=1), AfterValidator(_distinct)]
type SourceKind = Literal["requirements", "contract"]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Entity(_Record):
    id: Id
    states: References


class Source(_Record):
    id: Id
    kind: SourceKind
    version: Id
    checksum_sha256: Annotated[str, Field(alias="checksumSha256", pattern="^[0-9a-f]{64}$")]


class Feature(_Record):
    id: Id
    entity: Id
    states: References
    source: Id
    requirements: References
    contract: Id
    operations: References


class ProductKnowledge(_Record):
    api_version: Literal["qa.knowledge/v1"] = Field(alias="apiVersion")
    product: Id
    version: Id
    entities: Annotated[tuple[Entity, ...], Field(min_length=1)]
    sources: Annotated[tuple[Source, ...], Field(min_length=1)]
    features: Annotated[tuple[Feature, ...], Field(min_length=1)]


@dataclass(frozen=True)
class Artifact:
    """Trusted plugin index of requirement or contract IDs in one local artifact."""

    kind: SourceKind
    version: str
    content: bytes
    refs: frozenset[str]


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate key")
    return fields


def _validate(
    document: ProductKnowledge, product: str, registry: OperationRegistry, artifacts: Mapping[str, Artifact]
) -> None:
    entities = {item.id: item for item in document.entities}
    sources = {item.id: item for item in document.sources}
    if document.product != product or len(entities) != len(document.entities) or len(sources) != len(document.sources):
        raise ValueError("Invalid product or duplicate ID")
    if len({item.id for item in document.features}) != len(document.features):
        raise ValueError("Duplicate feature ID")
    for source in document.sources:
        artifact = artifacts[source.id]
        if (
            artifact.kind != source.kind
            or artifact.version != source.version
            or hashlib.sha256(artifact.content).hexdigest() != source.checksum_sha256
        ):
            raise ValueError("Source pin mismatch")
    operations = {op.id: op.contract_ref for op in registry.operations()}
    for feature in document.features:
        if not set(feature.states) <= set(entities[feature.entity].states):
            raise ValueError("Unknown state")
        if (
            sources[feature.source].kind != "requirements"
            or not set(feature.requirements) <= artifacts[feature.source].refs
        ):
            raise ValueError("Unknown requirement")
        contract = sources[feature.contract]
        for operation in feature.operations:
            ref = operations[operation]
            if (
                contract.kind != "contract"
                or not ref
                or ref.artifact != contract.id
                or ref.version != contract.version
                or ref.checksum_sha256 != contract.checksum_sha256
                or ref.operation_id not in artifacts[feature.contract].refs
            ):
                raise ValueError("Operation contract mismatch")


def load_knowledge(
    path: Path, *, product: str, registry: OperationRegistry, artifacts: Mapping[str, Artifact]
) -> ProductKnowledge:
    """Validate all references before returning any part of a product map."""
    try:
        raw = path.read_bytes()
        json.loads(raw, object_pairs_hook=_unique)
        document = ProductKnowledge.model_validate_json(raw)
        _validate(document, product, registry, artifacts)
    except (OSError, KeyError, ValueError, RecursionError):
        raise RuntimeFailure(
            ExitCode.INVALID_INPUT,
            "KNOWLEDGE_INVALID",
            "Invalid product map, source pin or reference.",
            source="knowledge",
        ) from None
    return document
