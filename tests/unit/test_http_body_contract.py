from __future__ import annotations

import httpx
import pytest
from pydantic import ValidationError

from qa_runtime.adapters.httpx import HttpxAdapter
from qa_runtime.authoring import registry_json_schema
from qa_runtime.errors import RuntimeFailure
from qa_runtime.handlers.http import HttpOperationHandler
from qa_runtime.models import ExecutionContext, HttpFile, HttpRequest, OperationDefinition, Profile

FILE = {"location": "file", "type": "object", "required": True}
FORM = {"location": "form", "type": "string", "required": True}
RAW = {"location": "raw", "type": "object", "required": True}
BINARY = {"filename": "sample.bin", "encoding": "base64", "data": "AP8="}
URL = "https://documents.example.invalid"
FILES = {"doc": HttpFile(filename="sample.bin", content=b"")}


def compile_http(parameters, **config):
    operation = OperationDefinition(
        id="send",
        parameters=parameters,
        config={"method": "POST", "service": "docs", "path": "/", **config},
    )
    profile = Profile.model_validate({"services": {"docs": {"baseUrl": URL}}})
    return HttpOperationHandler(object()).compile(operation, profile)


def test_authoring_schema_keeps_json_default():
    field = registry_json_schema()["$defs"]["HttpOperationConfig"]["properties"]["bodyKind"]
    assert field["default"] == "json"
    assert set(field["enum"]) == {"json", "form", "multipart", "raw"}


@pytest.mark.parametrize(
    "body",
    [
        {"json_body": False, "content": b""},
        {"json_body": {}, "data": {}},
        {"json_body": [], "files": FILES},
        {"data": {}, "content": b""},
        {"files": FILES, "content": b""},
        {"files": {}},
        {"data": {}},
        {"data": {"field": "text"}, "headers": {"content-TYPE": "text/plain"}},
        {"content": b"ok", "headers": {"Content-Length": "55"}},
        {"files": FILES, "headers": {"Content-Type": "multipart/form-data"}},
    ],
)
def test_invalid_request_bodies_are_rejected(body):
    with pytest.raises(ValidationError):
        HttpRequest(method="POST", url=URL, **body)


@pytest.mark.parametrize(
    "kind,parameters,config",
    [
        ("unknown", {}, {}),
        ("json", {"f": FILE}, {}),
        ("json", {"f": FORM}, {}),
        ("form", {"f": FORM, "doc": FILE}, {}),
        ("form", {"f": FORM | {"type": "object"}}, {}),
        ("form", {"f": FORM}, {"bodyRootParameter": "f"}),
        ("form", {"f": FORM, "h": {"location": "header", "name": "Content-Length"}}, {}),
        ("multipart", {"f": FILE, "a": {"location": "credential-body"}}, {}),
        ("multipart", {"f": FILE, "a": {"location": "body"}}, {}),
        ("multipart", {"f": FILE}, {"fixedBody": {"value": 1}}),
        ("multipart", {"a": FORM}, {}),
        ("multipart", {"f": FILE | {"required": False}}, {}),
        ("multipart", {"f": FILE | {"type": "string"}}, {}),
        ("multipart", {"f": FILE | {"default": BINARY}}, {}),
        ("multipart", {"f": FILE, "a": FORM | {"name": "f"}}, {}),
        ("multipart", {"f": FILE | {"name": "bad\r\nname"}}, {}),
        ("multipart", {"f": FILE, "h": {"location": "header", "name": "CONTENT-type"}}, {}),
        ("raw", {"a": RAW, "b": RAW}, {}),
        ("raw", {"a": RAW, "b": FORM}, {}),
        ("raw", {"a": RAW | {"required": False}}, {}),
    ],
)
def test_conflicting_declarations_fail_offline(kind, parameters, config):
    with pytest.raises(RuntimeFailure) as failure:
        compile_http(parameters, bodyKind=kind, **config)
    assert failure.value.code == "REGISTRY_INVALID"


@pytest.mark.parametrize(
    "change",
    [
        {"filename": "../sample.bin"},
        {"filename": "dir\\sample"},
        {"filename": "x\r\nX-Header: test"},
        {"filename": ".."},
        {"contentType": "text/plain\r\nX-Header: test"},
        {"contentType": "invalid"},
        {"path": "local.bin"},
        {"data": "invalid!"},
        {"data": 1234},
        {"encoding": "unsupported"},
    ],
)
def test_invalid_part_has_safe_error(change):
    plan = compile_http({"f": FILE}, bodyKind="multipart")
    with pytest.raises(RuntimeFailure) as failure:
        HttpOperationHandler.validate_input(plan, {"f": BINARY | change})
    assert failure.value.execution_outcome == "not_sent"
    assert "sample" not in str(failure.value) and BINARY["data"] not in str(failure.value)


def test_file_bound_applies_to_combined_decoded_bytes(monkeypatch):
    monkeypatch.setattr("qa_runtime.handlers.http_bodies.MAX_UPLOAD_BYTES", 4)
    plan = compile_http({"f": FILE, "g": FILE}, bodyKind="multipart")
    HttpOperationHandler.validate_input(plan, {"f": BINARY, "g": BINARY})
    with pytest.raises(RuntimeFailure, match="byte limit"):
        HttpOperationHandler.validate_input(plan, {"f": BINARY, "g": BINARY | {"encoding": "utf8", "data": "☃"}})


@pytest.mark.anyio
async def test_header_update_cannot_override_multipart_boundary():
    request = HttpRequest(method="POST", url=URL, files=FILES)
    changed = request.model_copy(update={"headers": {"Content-Type": "application/json"}})
    context = ExecutionContext(run_id="run", environment="qa", trace_id="trace", traceparent="parent")
    with pytest.raises(RuntimeFailure) as failure:
        await HttpxAdapter(object()).send(changed, context)
    assert failure.value.code == "HTTP_BODY_INVALID" and failure.value.execution_outcome == "not_sent"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "body, header",
    [
        ({"files": FILES}, "Content-Type"),
        ({"data": {"title": "test"}}, "content-type"),
        ({"files": FILES}, "Content-Length"),
        ({"data": {"title": "test"}}, "Transfer-Encoding"),
        ({"content": b"abc"}, "content-length"),
        ({"content": b"abc"}, "transfer-encoding"),
    ],
)
async def test_client_defaults_cannot_override_generated_framing(body, header):
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(200, json={})

    defaults = {"content-type": "application/json", "content-length": "99", "transfer-encoding": "chunked"}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), headers={header: defaults[header.lower()]}
    ) as client:
        context = ExecutionContext(run_id="run", environment="qa", trace_id="trace", traceparent="parent")
        with pytest.raises(RuntimeFailure) as failure:
            await HttpxAdapter(client).send(HttpRequest(method="POST", url=URL, **body), context)
        assert failure.value.code == "HTTP_BODY_INVALID" and failure.value.execution_outcome == "not_sent"
        assert not sent and client.headers[header] == defaults[header.lower()]


@pytest.mark.parametrize(("kind", "param"), [("multipart", FILE), ("raw", RAW)])
def test_nested_parameter_rules_cannot_rewrite_encoded_payloads(kind, param):
    # Generic enum normalization would change case-sensitive base64 data.
    properties = {"data": {"type": "string", "enum": ["YQ=="]}}
    with pytest.raises(RuntimeFailure) as failure:
        compile_http({"doc": param | {"properties": properties}}, bodyKind=kind)
    assert failure.value.code == "REGISTRY_INVALID"


@pytest.mark.anyio
async def test_explicit_raw_content_type_overrides_client_default_without_affecting_json():
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), headers={"Content-Type": "application/json"}
    ) as client:
        adapter = HttpxAdapter(client)
        context = ExecutionContext(run_id="run", environment="qa", trace_id="trace", traceparent="parent")
        raw = HttpRequest(method="PUT", url=URL, headers={"content-type": "text/plain"}, content=b"Data")
        await adapter.send(raw, context)
        await adapter.send(HttpRequest(method="POST", url=URL, json_body={"n": 1}), context)
    assert [(r.headers["content-type"], r.content) for r in sent] == [
        ("text/plain", b"Data"),
        ("application/json", b'{"n":1}'),
    ]
