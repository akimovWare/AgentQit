"""Decode caller parameters, JSON documents and checkpoint files for both CLI modes."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure


def _decode_value(value: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _parse_params(items: list[str], input_json: str | None) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if input_json:
        try:
            loaded = json.loads(input_json)
        except json.JSONDecodeError as error:
            raise RuntimeFailure(ExitCode.INVALID_INPUT, "INVALID_INPUT_JSON", str(error), source="cli") from error
        if not isinstance(loaded, dict):
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "INVALID_INPUT_JSON",
                "--input-json must contain a JSON object",
                source="cli",
            )
        result.update(loaded)
    for item in items:
        name, separator, value = item.partition("=")
        if not separator or not name:
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "INVALID_PARAM",
                f"parameter '{item}' must use KEY=VALUE syntax",
                source="cli",
            )
        if name in result:
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "DUPLICATE_PARAM",
                f"parameter '{name}' was provided more than once",
                source="cli",
            )
        result[name] = _decode_value(value)
    return result


def _input_document(path: Path) -> dict[str, Any]:
    try:
        if str(path) == "-":
            raw = sys.stdin.read(1_000_001)
        else:
            with path.open() as stream:
                raw = stream.read(1_000_001)
        if len(raw) > 1_000_000:
            raise ValueError("input too large")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("expected an object")
        return value
    except (OSError, ValueError) as error:
        raise RuntimeFailure(
            ExitCode.INVALID_INPUT,
            "INPUT_FILE_INVALID",
            "input file must contain one JSON object of at most 1 MB",
            source="cli",
        ) from error


def command_input(
    items: list[str],
    input_json: str | None,
    input_file: Path | None = None,
    after_cursor: Path | None = None,
) -> dict[str, Any]:
    if input_file is not None:
        if input_json is not None:
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "DUPLICATE_INPUT",
                "use either --input-json or --input-file",
                source="cli",
            )
        input_json = json.dumps(_input_document(input_file))
    params = _parse_params(items, input_json)
    if after_cursor is not None:
        if "after-cursor" in params:
            raise RuntimeFailure(
                ExitCode.INVALID_INPUT,
                "DUPLICATE_PARAM",
                "after-cursor was provided more than once",
                source="cli",
            )
        document = _input_document(after_cursor)
        if document.get("schema_version") == "qa.evidence/v1":
            document = document.get("result") or {}
        if not isinstance(document, dict):
            raise _invalid_cursor_file()
        if "result" in document:
            document = document.get("result") or {}
        if not isinstance(document, dict):
            raise _invalid_cursor_file()
        params["after-cursor"] = document.get("cursor", document)
    return params


def _invalid_cursor_file() -> RuntimeFailure:
    return RuntimeFailure(
        ExitCode.INVALID_INPUT,
        "INPUT_FILE_INVALID",
        "cursor file must contain a cursor object or a completed checkpoint result",
        source="cli",
    )
