"""Bind operator-selected local files to HTTP upload parameters."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Annotated, Any

import typer

from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.handlers.http_bodies import MAX_UPLOAD_BYTES
from qa_runtime.models import OperationDefinition

UploadOption = Annotated[
    list[str] | None, typer.Option("--upload", help="HTTP file or raw input as KEY=PATH. Repeatable.")
]


def add_uploads(operation: OperationDefinition, params: dict[str, Any], uploads: list[str]) -> None:
    """Only explicit CLI arguments can select a local file."""
    remaining = MAX_UPLOAD_BYTES
    for item in uploads:
        name, _, filename = item.partition("=")
        parameter = operation.parameters.get(name)
        if not filename or operation.kind != "http" or parameter is None or parameter.location not in {"file", "raw"}:
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "INVALID_PARAM",
                "--upload requires KEY=PATH for an HTTP file or raw parameter",
                source="cli",
            )
        if name in params:
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "DUPLICATE_PARAM",
                f"parameter '{name}' was provided more than once",
                source="cli",
            )
        path = Path(filename)
        try:
            if not path.is_file():
                raise ValueError
            with path.open("rb") as stream:
                content = stream.read(remaining + 1)
            if len(content) > remaining:
                raise ValueError
        except (OSError, ValueError) as error:
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "UPLOAD_INVALID",
                f"expected readable files totaling at most {MAX_UPLOAD_BYTES} bytes",
                source="cli",
            ) from error
        remaining -= len(content)
        payload = {"encoding": "base64", "data": base64.b64encode(content).decode("ascii")}
        if parameter.location == "file":
            payload["filename"] = path.name
        params[name] = payload
