"""Verify data-only releases before opening a run-owned workspace.

The host obtains the pin from its trusted release store. A package, prompt or
tool response cannot authorize itself. This module has no storage credentials.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Literal, Self
from zipfile import ZIP_STORED, BadZipFile, ZipFile, ZipInfo

import yaml
from pydantic import Field, model_validator

from qa_autonomous.sdk.design import Fingerprint
from qa_autonomous.sdk.messages import Id, Message, Positive, canonical, digest, rejected
from qa_runtime.errors import RuntimeFailure
from qa_runtime.models import OperationDefinition, RegistryDocument
from qa_runtime.registry import OperationRegistry

type Version = Annotated[str, Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+(?:(?:[ab]|rc)[0-9]+)?$")]
type Kind = Literal["operations", "contract", "guide"]
type Name = Annotated[
    str,
    Field(max_length=240, pattern=r"^(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.(?:yaml|yml|json|md)$"),
]
MAX_FILE = 2 * 1024 * 1024
MAX_BUNDLE = 16 * 1024 * 1024


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Compatibility(Message):
    agentqit: Version
    plugin: Version


class File(Message):
    path: Name
    kind: Kind
    sha256: Fingerprint

    @model_validator(mode="after")
    def validate_suffix(self) -> Self:
        if (self.kind == "guide") != self.path.endswith(".md"):
            raise ValueError("File kind and suffix do not match")
        return self


class Definition(Message):
    id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")]
    definition_sha256: Fingerprint
    contract_sha256: Fingerprint
    mutating: bool


class Target(Message):
    product: Id
    profile: Id
    environment: Literal["qa", "local"]


class Release(Target):
    schema_id: Literal["qa.catalog/v1"] = Field(alias="schema")
    version: Version
    source_revision: Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
    archive_sha256: Fingerprint
    compatible: Annotated[tuple[Compatibility, ...], Field(min_length=1, max_length=64)]
    files: Annotated[tuple[File, ...], Field(min_length=1, max_length=2048)]
    operations: Annotated[tuple[Definition, ...], Field(min_length=1, max_length=2048)]

    @model_validator(mode="after")
    def distinct(self) -> Self:
        for values in (
            self.compatible,
            tuple(f.path.casefold() for f in self.files),
            tuple(op.id for op in self.operations),
        ):
            if len(set(values)) != len(values):
                raise ValueError("Duplicate release entry")
        return self


class Pin(Target):
    generation: Positive
    manifest_sha256: Fingerprint
    archive_sha256: Fingerprint
    approval: Id


@dataclass(frozen=True)
class Package:
    manifest: bytes
    archive: bytes


@dataclass(frozen=True)
class Snapshot:
    pin: Pin
    release: Release
    document: bytes
    files: tuple[tuple[str, bytes], ...]

    def registry(self) -> OperationRegistry:
        return OperationRegistry(RegistryDocument.model_validate_json(self.document))

    def verify_operation(self, operation: OperationDefinition) -> None:
        if not any(
            item.id == operation.id
            and item.definition_sha256 == digest(operation)
            and item.mutating is operation.mutating
            for item in self.release.operations
        ):
            raise rejected("CATALOG_MISMATCH")


class _Unique(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep=deep)
        if len(result) != len(node.value):
            raise rejected("CATALOG_DUPLICATE_KEY")
        return result


def _pairs(items):
    result = dict(items)
    if len(result) != len(items):
        raise rejected("CATALOG_DUPLICATE_KEY")
    return result


def _parse(raw: bytes) -> dict:
    # No aliases, user-defined YAML tags or external resolution.
    text = raw.decode("utf-8")
    if any(
        isinstance(t, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken, yaml.tokens.TagToken)) for t in yaml.scan(text)
    ):
        raise rejected("CATALOG_UNSUPPORTED")
    data = yaml.load(text, Loader=_Unique)
    if not isinstance(data, dict):
        raise rejected("CATALOG_UNSUPPORTED")
    return data


def _contract(raw: bytes) -> None:
    todo = [_parse(raw)]
    while todo:
        node = todo.pop()
        if isinstance(node, dict):
            if {"$ref", "$dynamicRef", "$recursiveRef"} & node.keys():
                raise rejected("CATALOG_UNRESOLVED_REFERENCE")
            todo.extend(node.values())
        elif isinstance(node, list):
            todo.extend(node)


def _operations(raw: bytes) -> list[OperationDefinition]:
    """The host binds the service. A release supplies only relative HTTP operations."""
    doc = RegistryDocument.model_validate(_parse(raw))
    if doc.codecs:
        raise rejected("CATALOG_UNSUPPORTED")
    for op in doc.operations:
        cfg = op.config
        path = cfg.get("path")
        service = cfg.get("service")
        if (
            op.kind != "http"
            or set(cfg) != {"method", "service", "path"}
            or cfg["method"] not in (("POST", "PUT", "DELETE", "PATCH") if op.mutating else ("GET", "HEAD"))
            or not isinstance(service, str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", service)
            or not isinstance(path, str)
            or not re.fullmatch(r"/[a-zA-Z0-9._~{}/-]*", path)
            or "//" in path
            or set(path.split("/")) & {".", ".."}
        ):
            raise rejected("CATALOG_UNSUPPORTED")
    return doc.operations


def package(
    *,
    target: Target,
    version: str,
    revision: str,
    compatible: tuple[Compatibility, ...],
    files: Mapping[str, tuple[Kind, bytes]],
    contracts: Mapping[str, str],
) -> Package:
    """Build deterministic ZIP_STORED bytes from trusted inputs. Each contract is a resolved file."""
    entries = []
    bindings = []
    operations = []
    output = io.BytesIO()
    with ZipFile(output, "w", compression=ZIP_STORED) as archive:
        for path, (kind, raw) in sorted(files.items()):
            if len(raw) > MAX_FILE or output.tell() + len(raw) > MAX_BUNDLE:
                raise rejected("CATALOG_SIZE")
            entry = File(path=path, kind=kind, sha256=sha256(raw))
            entries.append(entry)
            if kind == "operations":
                operations.extend(_operations(raw))
            if kind == "contract":
                _contract(raw)
            raw.decode("utf-8")
            info = ZipInfo(path)
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o400) << 16
            archive.writestr(info, raw)
    if len(contracts) != len(operations) or set(contracts) != {op.id for op in operations}:
        raise rejected("CATALOG_INCOMPLETE")
    for op in sorted(operations, key=lambda o: o.id):
        path = contracts[op.id]
        if path not in files or files[path][0] != "contract":
            raise rejected("CATALOG_INCOMPLETE")
        bindings.append(
            Definition(
                id=op.id, definition_sha256=digest(op), contract_sha256=sha256(files[path][1]), mutating=op.mutating
            )
        )
    body = output.getvalue()
    manifest = Release(
        schema="qa.catalog/v1",
        **target.model_dump(),
        version=version,
        source_revision=revision,
        archive_sha256=sha256(body),
        compatible=compatible,
        files=tuple(entries),
        operations=tuple(bindings),
    )
    if len(body) > MAX_BUNDLE or len(canonical(manifest)) > MAX_FILE:
        raise rejected("CATALOG_SIZE")
    return Package(canonical(manifest), body)


def verify(
    bundle: Package, *, pin: Pin, target: Target, runtime: Compatibility, approved: tuple[Definition, ...]
) -> Snapshot:
    """No extraction, dynamic import or fallback. Re-check the independent approval on every activation."""
    if (
        len(bundle.manifest) > MAX_FILE
        or len(bundle.archive) > MAX_BUNDLE
        or sha256(bundle.manifest) != pin.manifest_sha256
        or sha256(bundle.archive) != pin.archive_sha256
    ):
        raise rejected("CATALOG_INTEGRITY")
    try:
        doc = json.loads(bundle.manifest, object_pairs_hook=_pairs)
        release = Release.model_validate_json(canonical(doc))
        scope = target.model_dump()
        if (
            any(getattr(pin, k) != v or getattr(release, k) != v for k, v in scope.items())
            or release.archive_sha256 != pin.archive_sha256
            or runtime not in release.compatible
            or len(approved) != len(release.operations)
            or set(approved) != set(release.operations)
        ):
            raise rejected("CATALOG_MISMATCH")
        contents = []
        ops = []
        contracts = set()
        by_name = {item.path: item for item in release.files}
        with ZipFile(io.BytesIO(bundle.archive)) as archive:
            members = archive.infolist()
            if len(members) != len(by_name) or {e.filename for e in members} != set(by_name):
                raise rejected("CATALOG_INCOMPLETE")
            for member in members:
                if (
                    member.orig_filename != member.filename
                    or member.is_dir()
                    or member.flag_bits & 1
                    or member.compress_type != ZIP_STORED
                    or member.compress_size != member.file_size
                    or member.file_size > MAX_FILE
                    or not stat.S_ISREG(member.external_attr >> 16)
                ):
                    raise rejected("CATALOG_UNSUPPORTED")
                entry = by_name[member.filename]
                raw = archive.read(member)
                if sha256(raw) != entry.sha256:
                    raise rejected("CATALOG_INTEGRITY")
                raw.decode("utf-8")
                if entry.kind == "operations":
                    ops.extend(_operations(raw))
                if entry.kind == "contract":
                    _contract(raw)
                    contracts.add(entry.sha256)
                contents.append((entry.path, raw))
        if (
            len(ops) != len(approved)
            or {o.id for o in ops} != {o.id for o in approved}
            or any(o.contract_sha256 not in contracts for o in approved)
        ):
            raise rejected("CATALOG_INCOMPLETE")
        registry = RegistryDocument(apiVersion="qa.runtime/v1", kind="OperationRegistry", operations=ops)
        OperationRegistry(registry)
        snapshot = Snapshot(pin, release, canonical(registry), tuple(contents))
        for operation in ops:
            snapshot.verify_operation(operation)
        return snapshot
    except RuntimeFailure:
        raise
    except (
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        BadZipFile,
        RuntimeError,
        NotImplementedError,
        yaml.YAMLError,
    ):
        raise rejected("CATALOG_INVALID") from None
