"""Project authoring stays local and usable by different callers of the runtime."""

import hashlib
import json

import pytest
from typer.testing import CliRunner

from qa_cli.app import app
from qa_runtime.api import AgentQit
from qa_runtime.errors import RuntimeFailure
from qa_runtime.models import HttpResult
from qa_runtime.project_onboarding import onboard_project
from qa_runtime.workspace import Workspace


def read(op, schema="Item"):
    return {
        "operationId": op,
        "responses": {"200": {"content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{schema}"}}}}},
    }


def project():
    return {
        "openapi": "3.0.3",
        "info": {"title": "Warehouse", "version": "1"},
        "servers": [{"url": "http://source.invalid/sample/v1/"}],
        "paths": {
            "/items/{itemId}": {
                "parameters": [
                    {
                        "name": "itemId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer", "format": "int32", "minimum": 0},
                    }
                ],
                "get": read("getItem"),
                "delete": read("removeItem"),
            },
            "/items": {
                "get": dict(
                    read("listItems", "Page"),
                    parameters=[
                        {
                            "name": "size",
                            "in": "query",
                            "schema": {
                                "type": "integer",
                                "format": "int32",
                                "minimum": 1,
                                "maximum": 100,
                                "default": 45,
                            },
                        }
                    ],
                ),
                "head": read("checkItems"),
                "post": read("addItem"),
            },
            "/restricted": {"get": dict(read("restricted"), security=[{"session": []}])},
            "/events": {
                "get": dict(read("events"), parameters=[{"name": "keys", "in": "query", "schema": {"type": "array"}}])
            },
        },
        "components": {
            "schemas": {
                "Item": {
                    "allOf": [
                        {"$ref": "#/components/schemas/Record"},
                        {"type": "object", "properties": {"other": {"$ref": "#/components/schemas/Item"}}},
                    ]
                },
                "Record": {"type": "object", "example": {"$ref": "#/components/schemas/Private"}},
                "Page": {
                    "type": "object",
                    "properties": {"items": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}}},
                },
            }
        },
    }


def write(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def test_discover_compile_and_index_read_only_workspace(tmp_path):
    source = write(tmp_path / "src" / "openapi.yml", project())
    for noise in ["vendor", "node_modules", ".git", "build"]:
        write(tmp_path / noise / "swagger.yaml", {})
    (tmp_path / "linked").symlink_to(tmp_path / "src", target_is_directory=True)
    (tmp_path / "swagger.yml").symlink_to(source)
    directory = tmp_path / "output"
    summary = onboard_project(tmp_path, directory, "warehouse")
    ws = Workspace.load(directory, env={})
    assert summary["compiled"] and summary["reviewRequired"] and not summary["networkChecked"]
    assert summary["selected"] == ws.registry.ids() == ["getItem", "listItems", "restricted"]
    assert summary["authReview"] == ["restricted"]
    assert ws.profile.services["warehouse"].base_url == "https://api.invalid/sample/v1"
    assert ws.profile.environment == "unconfigured" and not ws.manifest.auth
    assert all(not item.mutating and item.admission == "prototype" for item in ws.registry.operations())
    assert ws.registry.get("listItems").parameters["size"].default is None
    report = json.loads((directory / "onboarding.json").read_text())
    assert report["sources"] == {"src/openapi.yml": hashlib.sha256(source.read_bytes()).hexdigest()}
    assert report["excluded"] == ["checkItems"]
    assert {x["method"] for x in report["skipped"]} == {"DELETE", "POST", "GET"}
    assert report["jsonResponseRefs"]["listItems"] == ["Page"]
    assert report["schemaLinks"] == {"Page": ["Item"], "Item": ["Item", "Record"], "Record": []}
    assert "source.invalid" not in "".join(f.read_text() for f in directory.iterdir())
    second = tmp_path / "second"
    onboard_project(source, second, "warehouse", contract_root=tmp_path)
    for path in directory.iterdir():
        assert path.read_bytes() == (second / path.name).read_bytes()


@pytest.mark.anyio
async def test_cli_selection_and_python_observation_use_the_same_workspace(tmp_path):
    source = write(tmp_path / "api.json", project())
    dest = tmp_path / "review"
    result = CliRunner().invoke(
        app,
        [
            "workspace",
            "onboard",
            "--source",
            str(source),
            "--directory",
            str(dest),
            "--name",
            "team-one",
            "--operation",
            "getItem",
            "--operation",
            "listItems",
            "--base-path",
            "/reviewed",
        ],
    )
    assert result.exit_code == 0 and not result.stderr
    assert json.loads(result.stdout)["result"]["selected"] == ["getItem", "listItems"]
    calls = []

    class Local:
        async def send(self, request, context):
            calls.append((request.method, request.url, request.query))
            return HttpResult(status_code=200, body={"id": 42})

        async def aclose(self):
            pass

    async with AgentQit(dest, http_factory=Local) as client:
        for op, inputs in [
            ("getItem", {"itemId": 2147483648}),
            ("getItem", {"itemId": -1}),
            ("listItems", {"size": 101}),
            ("listItems", {"size": 0}),
            ("removeItem", {}),
            ("restricted", {}),
        ]:
            assert (await client.plan(op, inputs)).exit_code
        assert (await client.plan("getItem", {"itemId": 2147483647})).exit_code == 0
        assert (await client.plan("listItems")).exit_code == 0
        assert not calls
        async with client.session() as session:
            assert (await session.observe("getItem", {"itemId": 42})).exit_code == 0
            assert (await session.observe("listItems", {"size": 2})).exit_code == 0
    assert calls[0] == ("GET", "https://api.invalid/reviewed/items/42", {})
    assert calls[1][:2] == ("GET", "https://api.invalid/reviewed/items") and str(calls[1][2]["size"]) == "2"


@pytest.mark.parametrize(
    "operations", [["addItem"], ["missing"], ["events"], ["getItem", "getItem"], ["getItem", "checkItems"]]
)
def test_requested_subset_never_silently_widens_or_shrinks(tmp_path, operations):
    source = write(tmp_path / "openapi.json", project())
    with pytest.raises(RuntimeFailure) as error:
        onboard_project(source, tmp_path / "out", "sample", operations=operations)
    assert error.value.code == "PROJECT_SELECTION_INVALID" and not (tmp_path / "out").exists()


def test_cli_reports_ambiguous_discovery_then_refuses_existing_directory(tmp_path):
    args = ["workspace", "onboard", "--source", str(tmp_path), "--directory", str(tmp_path / "out"), "--name", "sample"]
    runner = CliRunner()
    for candidates in ([], ["first/openapi.yml", "second/swagger.json"]):
        for candidate in candidates:
            write(tmp_path / candidate, project())
        result = runner.invoke(app, args)
        assert result.exit_code != 0
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "PROJECT_CONTRACT_REQUIRED" and error["details"]["candidates"] == candidates
    args[3] = str(tmp_path / "first")
    assert runner.invoke(app, args).exit_code == 0
    marker = tmp_path / "out" / "profile.yaml"
    marker.write_text("keep")
    assert json.loads(runner.invoke(app, args).stdout)["error"]["code"] == "WORKSPACE_EXISTS"
    assert marker.read_text() == "keep"


@pytest.mark.parametrize(
    "url",
    [
        "https://service.invalid/a/../b",
        "https://{region}.invalid",
        "/a?b=1",
        "/a#b",
        "https://user@service.invalid",
        "/a/%2e%2e/b",
        "relative",
    ],
)
def test_unsafe_or_ambiguous_server_needs_a_reviewed_prefix(tmp_path, url):
    doc = project()
    doc["servers"] = [{"url": url}]
    src = write(tmp_path / "spec", doc)
    with pytest.raises(RuntimeFailure) as error:
        onboard_project(src, tmp_path / "out", "sample")
    assert error.value.code == "PROJECT_BASE_PATH_REQUIRED" and not (tmp_path / "out").exists()
    assert onboard_project(src, tmp_path / "out", "sample", base_path="/")["basePath"] == "/"


def test_selected_server_overrides_and_empty_get_set(tmp_path):
    doc = project()
    doc["paths"]["/items"]["get"]["servers"] = [{"url": "/custom"}]
    src = write(tmp_path / "spec", doc)
    with pytest.raises(RuntimeFailure) as exc:
        onboard_project(src, tmp_path / "out", "sample")
    assert exc.value.code == "PROJECT_BASE_PATH_REQUIRED"
    onboard_project(src, tmp_path / "out", "sample", operations=["getItem"])
    doc["paths"] = {"/items": {"post": read("add")}}
    with pytest.raises(RuntimeFailure) as exc:
        onboard_project(write(src, doc), tmp_path / "none", "sample")
    assert exc.value.code == "PROJECT_NO_READS" and not (tmp_path / "none").exists()


def test_local_references_require_explicit_root_and_are_pinned(tmp_path):
    doc = project()
    doc["paths"]["/items/{itemId}"]["parameters"] = [{"$ref": "../id.json"}]
    src = write(tmp_path / "api" / "openapi.json", doc)
    write(
        tmp_path / "id.json",
        {"name": "itemId", "in": "path", "required": True, "schema": {"type": "integer", "format": "int32"}},
    )
    with pytest.raises(RuntimeFailure):
        onboard_project(src, tmp_path / "out", "sample", operations=["getItem"])
    onboard_project(src, tmp_path / "out", "sample", contract_root=tmp_path, operations=["getItem"])
    report = json.loads((tmp_path / "out" / "onboarding.json").read_text())
    assert set(report["sources"]) == {"api/openapi.json", "id.json"}


def test_cleanup_on_failed_roundtrip(tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError

    monkeypatch.setattr(Workspace, "load", broken)
    with pytest.raises(RuntimeFailure) as exc:
        onboard_project(write(tmp_path / "openapi.json", project()), tmp_path / "out", "sample")
    assert exc.value.code == "PROJECT_IO_ERROR" and not (tmp_path / "out").exists()


def test_multiple_servers_require_explicit_base_path(tmp_path):
    doc = project()
    doc["servers"].append({"url": "https://other.invalid/more"})
    source = write(tmp_path / "openapi.yaml", doc)
    with pytest.raises(RuntimeFailure) as exc:
        onboard_project(source, tmp_path / "out", "sample")
    assert exc.value.code == "PROJECT_BASE_PATH_REQUIRED"
    assert onboard_project(source, tmp_path / "out", "sample", base_path="/v2/")["basePath"] == "/v2"


def test_unresolved_response_links_are_hints_and_do_not_read_files(tmp_path):
    doc = project()
    del doc["servers"]
    doc["components"]["schemas"]["Item"] = {
        "properties": {
            "customer": {"$ref": "#/components/schemas/Missing"},
            "item": {"$ref": "remote.json#/components/schemas/Hidden"},
        }
    }
    source = write(tmp_path / "openapi.yaml", doc)
    write(tmp_path / "remote.json", {"components": {"schemas": {"Hidden": {"type": "string"}}}})
    dest = tmp_path / "out"
    onboard_project(source, dest, "sample", operations=["getItem"], contract_root=tmp_path)
    report = json.loads((dest / "onboarding.json").read_text())
    assert report["basePath"] == "/" and list(report["sources"]) == ["openapi.yaml"]
    assert report["schemaLinks"] == {"Item": ["Missing"], "Missing": None}
