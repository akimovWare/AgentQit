"""Offline bindings and bounded, in-memory inputs for non-JSON HTTP requests."""

from __future__ import annotations

import base64
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.models import HttpFile, HttpMediaType, OperationDefinition

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
BodyKind = Literal["json", "form", "multipart", "raw"]

_LOCATIONS = {
    "json": {"body", "credential-body"},
    "form": {"form"},
    "multipart": {"form", "file"},
    "raw": {"raw"},
}
_BODY_LOCATIONS = set.union(*_LOCATIONS.values())


def validate_bindings(operation: OperationDefinition, kind: BodyKind) -> None:
    def invalid(message: str) -> RuntimeFailure:
        return RuntimeFailure(
            ExitCode.INVALID_INPUT, "REGISTRY_INVALID", f"HTTP operation '{operation.id}' {message}", source="registry"
        )

    names = set()
    required = set()
    for name, param in operation.parameters.items():
        location = param.location
        wire = param.wire_name or name
        if (
            kind != "json"
            and location == "header"
            and wire.lower() in {"content-type", "content-length", "transfer-encoding"}
        ):
            raise invalid(f"cannot override the generated '{wire}' header")
        if location not in _BODY_LOCATIONS:
            continue
        if location not in _LOCATIONS[kind]:
            raise invalid(f"cannot use location '{location}' with bodyKind '{kind}'")
        if kind == "json":
            continue
        if not re.fullmatch(r'[^"\\\x00-\x1f\x7f]+', wire) or wire in names:
            raise invalid("requires distinct, safe form and file field names")
        names.add(wire)
        if param.required:
            required.add(location)
        if location == "form":
            if param.value_type not in {"string", "boolean", "integer", "number"}:
                raise invalid(f"requires a scalar type for form parameter '{name}'")
        elif param.value_type != "object" or param.default is not None or param.properties is not None:
            raise invalid(f"requires type object without a default or nested properties for '{name}'")

    if kind == "multipart" and "file" not in required:
        raise invalid("requires at least one required file parameter for multipart")
    if kind == "form" and "form" not in required:
        raise invalid("requires at least one required form parameter")
    if kind == "raw" and (len(names) != 1 or "raw" not in required):
        raise invalid("requires exactly one required raw parameter")


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    encoding: Literal["base64", "utf8"]
    data: str
    content_type: HttpMediaType = Field(default="application/octet-stream", alias="contentType")

    def decode(self, remaining: int) -> bytes:
        if self.encoding == "base64":
            if len(self.data) > 4 * ((remaining + 2) // 3):
                raise ValueError
            content = base64.b64decode(self.data, validate=True)
        else:
            if len(self.data) > remaining:
                raise ValueError
            content = self.data.encode()
        if len(content) > remaining:
            raise ValueError
        return content


class _Upload(_Payload):
    filename: str


def request_parts(operation: OperationDefinition, params: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    fields: dict[str, str] = {}
    files: dict[str, HttpFile] = {}
    remaining = MAX_UPLOAD_BYTES
    for name, param in operation.parameters.items():
        if name not in params:
            continue
        value = params[name]
        wire = param.wire_name or name
        try:
            if param.location == "form":
                fields[wire] = str(value).lower() if isinstance(value, bool) else str(value)
            elif param.location == "file":
                upload = _Upload.model_validate(value)
                content = upload.decode(remaining)
                remaining -= len(content)
                files[wire] = HttpFile(filename=upload.filename, content=content, content_type=upload.content_type)
            elif param.location == "raw":
                payload = _Payload.model_validate(value)
                headers["content-type"] = payload.content_type
                return {"content": payload.decode(remaining)}
        except ValueError as error:
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "INVALID_PARAM",
                f"invalid payload for '{name}': check encoding, metadata and combined {MAX_UPLOAD_BYTES} byte limit",
                source="input",
                execution_outcome="not_sent",
            ) from error
    return {"data": fields or None, "files": files or None}
