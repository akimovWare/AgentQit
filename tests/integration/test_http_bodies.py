from __future__ import annotations

import json
import shutil
from email import policy
from email.parser import BytesParser
from pathlib import Path

import httpx
import pytest
from mcp import Client
from typer.testing import CliRunner

from qa_cli.app import app
from qa_mcp.server import create_server
from qa_runtime.adapters.httpx import HttpxAdapter
from qa_runtime.application import WorkspaceApplication
from qa_runtime.ports.product import ProductPlugin
from qa_runtime.workspace import Workspace

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "http-bodies"


@pytest.fixture
def requests(monkeypatch):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(201, json={"id": "example"})

    def client(self, tls_ref):
        if tls_ref not in self._clients:
            self._clients[tls_ref] = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        return self._clients[tls_ref]

    monkeypatch.setattr(HttpxAdapter, "_client_for", client)
    return calls


def parts(request):
    header = request.headers["content-type"]
    assert header.startswith("multipart/form-data; boundary=")
    assert int(request.headers["content-length"]) == len(request.content)
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {header}\r\n\r\n".encode() + request.content
    )
    assert message.is_multipart() and not message.defects
    return {
        part.get_param("name", header="content-disposition"): (
            part.get_filename(),
            part.get_content_type(),
            part.get_payload(decode=True),
        )
        for part in message.iter_parts()
    }


@pytest.mark.parametrize("workspace", [True, False])
def test_cli_upload_reads_only_explicit_file_and_masks_plan(tmp_path, monkeypatch, requests, workspace):
    prefix = ["workspace"] if workspace else []
    options = ["--workspace", str(EXAMPLE)] if workspace else []
    plugin = ProductPlugin("sample", EXAMPLE / "operations.yaml")
    monkeypatch.setattr("qa_runtime.plugins.product_plugin_for", lambda _: plugin)
    monkeypatch.setenv("QA_CLI_PRODUCT", "sample")
    monkeypatch.setenv("QA_CLI_PROFILES_DIR", str(EXAMPLE))
    monkeypatch.setenv("QA_CLI_PROFILE", "profile")
    source = tmp_path / "local.bin"
    source.write_bytes(b"\x00\xffab")
    args = ["documents.upload", *options, "--upload", f"document={source}", "--param", "caption=A & B"]
    runner = CliRunner()
    plan = runner.invoke(app, [*prefix, "plan", *args])
    assert plan.exit_code == 0, plan.output
    assert json.loads(plan.stdout)["result"]["input"] == {"document": "***", "caption": "A & B"}
    assert source.name not in plan.stdout and "AP9hYg==" not in plan.stdout
    blocked = runner.invoke(app, [*prefix, "invoke", *args])
    assert blocked.exit_code != 0 and requests == []
    result = runner.invoke(app, [*prefix, "invoke", *args, "--allow-mutation"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["result"]["body"] == {"id": "example"}
    (request,) = requests
    assert parts(request) == {
        "attachment": ("local.bin", "application/octet-stream", source.read_bytes()),
        "title": (None, "text/plain", b"A & B"),
    }


@pytest.mark.parametrize(
    "key,code", [("caption", "INVALID_PARAM"), ("preview", "UPLOAD_INVALID"), ("document", "DUPLICATE_PARAM")]
)
def test_upload_errors_do_not_echo_host_paths(key, code, tmp_path, requests):
    args = [
        "workspace",
        "invoke",
        "documents.upload",
        "--workspace",
        str(EXAMPLE),
        "--allow-mutation",
        "--input-file",
        str(EXAMPLE / "input.json"),
        "--upload",
        f"{key}={tmp_path / 'absent.bin'}",
    ]
    response = CliRunner().invoke(app, args)
    assert json.loads(response.stdout)["error"]["code"] == code
    assert "absent.bin" not in response.output and requests == []


@pytest.mark.anyio
async def test_mcp_multipart_evidence_and_rejection(tmp_path, requests):
    directory = shutil.copytree(EXAMPLE, tmp_path / "workspace")
    inputs = json.loads((directory / "input.json").read_text())
    inputs["preview"] = {"filename": "preview.txt", "contentType": "text/plain", "encoding": "utf8", "data": "☃"}
    server = create_server(directory, mutations_allowed=True)
    async with Client(server) as client:
        session = await client.call_tool("open_session", {})
        sid = session.structured_content["result"]["session_id"]
        args = {"operation_id": "documents.upload", "inputs": inputs}
        plan = await client.call_tool("plan_operation", args)
        masked = {"document": "***", "preview": "***", "caption": "Example document"}
        assert plan.structured_content["result"]["input"] == masked and not requests
        args.update(session_id=sid, allow_mutation=True)
        result = await client.call_tool("invoke_operation", args)
        assert result.structured_content["result"]["status_code"] == 201
        rejected = await client.call_tool("invoke_operation", args | {"inputs": {"document": {"path": "local.bin"}}})
        assert rejected.is_error and rejected.structured_content["error"]["execution_outcome"] == "not_sent"
        evidence = await client.call_tool("read_evidence", {"session_id": sid, "detail": True})
        records = evidence.structured_content["result"]["attempts"]
        assert len(records) == 2
        assert any(record["input"] == record["requested_input"] == masked for record in records)
        assert all(record["requested_input"]["document"] == "***" for record in records)
        assert "AP9hYg==" not in str(records) and "local.bin" not in str(records)
    (request,) = requests
    assert request.headers["traceparent"]
    assert parts(request) == {
        "attachment": ("sample.bin", "application/octet-stream", b"\x00\xffab"),
        "title": (None, "text/plain", b"Example document"),
        "preview": ("preview.txt", "text/plain", "☃".encode()),
    }


@pytest.mark.anyio
async def test_form_and_raw_wire_encoding(requests):
    app = WorkspaceApplication(Workspace.load(EXAMPLE), mutations_allowed=True)
    try:
        result = await app.invoke("documents.search", {"query": "a + & ☃"})
        assert result.exit_code == 0
        assert requests[0].headers["content-type"] == "application/x-www-form-urlencoded"
        assert requests[0].content == b"q=a+%2B+%26+%E2%98%83&archived=false"
        for data, expected in [("AP8=", b"\x00\xff"), ("", b"")]:
            payload = {"encoding": "base64", "data": data, "contentType": "image/png"}
            inputs = {"id": "a/b", "payload": payload}
            plan = await app.plan("documents.replace", inputs)
            assert plan.result["input"] == {"id": "a/b", "payload": "***"}
            result = await app.invoke("documents.replace", inputs, allow_mutation=True)
            assert result.exit_code == 0
            assert requests[-1].url.raw_path == b"/documents/a%2Fb"
            assert requests[-1].headers["content-type"] == "image/png"
            assert requests[-1].content == expected
    finally:
        await app.aclose()


def test_cli_raw_file_limit_and_binary_content(requests, tmp_path, monkeypatch):
    monkeypatch.setattr("qa_cli.uploads.MAX_UPLOAD_BYTES", 2)
    source = tmp_path / "sample.bin"
    args = [
        "workspace",
        "invoke",
        "documents.replace",
        "--workspace",
        str(EXAMPLE),
        "--allow-mutation",
        "--param",
        "id=sample",
        "--upload",
        f"payload={source}",
    ]
    source.write_bytes(b"abc")
    rejected = CliRunner().invoke(app, args)
    assert json.loads(rejected.stdout)["error"]["code"] == "UPLOAD_INVALID" and not requests
    source.write_bytes(b"\x00\xff")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    (request,) = requests
    assert request.content == source.read_bytes()
    assert request.headers["content-type"] == "application/octet-stream"


@pytest.mark.parametrize("workspace", [True, False])
def test_cli_invokes_multipart_from_json_input_file(monkeypatch, requests, workspace):
    plugin = ProductPlugin("sample", EXAMPLE / "operations.yaml")
    monkeypatch.setattr("qa_runtime.plugins.product_plugin_for", lambda _: plugin)
    monkeypatch.setenv("QA_CLI_PRODUCT", "sample")
    monkeypatch.setenv("QA_CLI_PROFILES_DIR", str(EXAMPLE))
    args = ["invoke", "documents.upload", "--input-file", str(EXAMPLE / "input.json"), "--allow-mutation"]
    if workspace:
        args = ["workspace", *args, "--workspace", str(EXAMPLE)]
    else:
        args.extend(["--profile", "profile"])
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    response = json.loads(result.stdout)["result"]
    assert response["status_code"] == 201 and response["body"] == {"id": "example"}
    (request,) = requests
    assert parts(request) == {
        "attachment": ("sample.bin", "application/octet-stream", b"\x00\xffab"),
        "title": (None, "text/plain", b"Example document"),
    }
