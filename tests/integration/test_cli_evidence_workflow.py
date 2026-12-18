from __future__ import annotations

import asyncio
import json
from pathlib import Path

import anyio
import httpx
import pytest
from typer.testing import CliRunner

from qa_cli.app import app
from qa_mcp.rendering import tool_result
from qa_runtime.adapters.httpx import HttpxAdapter
from qa_runtime.contracts import ExitCode
from qa_runtime.engine import QaRuntime
from qa_runtime.errors import RuntimeFailure
from qa_runtime.evidence import RunStore
from qa_runtime.handlers.http import HttpOperationHandler
from qa_runtime.ports.product import ProductPlugin
from qa_runtime.registry import OperationRegistry


@pytest.fixture
def environment(monkeypatch, tmp_path):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    profile = profiles / "qa.yaml"
    profile.write_text("environment: qa\nservices:\n  fake:\n    baseUrl: https://fake.invalid\n")
    registry = tmp_path / "registry.yaml"
    registry.write_text(
        json.dumps(
            {
                "apiVersion": "qa.runtime/v1",
                "kind": "OperationRegistry",
                "operations": [
                    {
                        "id": "create",
                        "kind": "http",
                        "mutating": True,
                        "parameters": {
                            "amount": {
                                "type": "number",
                                "minimum": 0,
                                "exclusiveMinimum": True,
                                "required": True,
                                "location": "body",
                            }
                        },
                        "config": {"service": "fake", "method": "POST", "path": "/create"},
                    },
                    {"id": "read", "kind": "http", "config": {"service": "fake", "method": "GET", "path": "/read"}},
                ],
            }
        )
    )
    calls = []

    def handle(request):
        calls.append(request)
        if request.url.path == "/decimal":
            return httpx.Response(200, content=b'{"value":12345678901.12345678,"count":2,"items":[1.2e-20,null]}')
        return httpx.Response(200, json={"id": "saved-id", "password": "canary-secret"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    plugin = ProductPlugin(product_id="fake", registry_path=registry)
    monkeypatch.setattr("qa_runtime.plugins.product_plugin_for", lambda _: plugin)
    monkeypatch.setattr("qa_runtime.adapters.httpx.HttpxAdapter", lambda **kwargs: HttpxAdapter(client, **kwargs))
    monkeypatch.setenv("QA_CLI_PRODUCT", "fake")
    monkeypatch.setenv("QA_CLI_PROFILES_DIR", str(profiles))
    monkeypatch.setenv("QA_CLI_PROFILE", "qa")
    return {"calls": calls, "registry": registry, "run": tmp_path / "run", "plugin": plugin, "profile": profile}


def invoke(*args, **kwargs):
    result = CliRunner().invoke(app, list(args), **kwargs)
    assert result.stderr == "" and len(result.stdout.splitlines()) == 1
    payload = json.loads(result.stdout)
    assert payload["exit_code"] == result.exit_code
    return result.exit_code, payload


@pytest.mark.parametrize(
    ("profile_setting", "expected"),
    [
        ("", {"value": 12345678901.123457, "count": 2, "items": [1.2e-20, None]}),
        ("httpResponseDecimals: true\n", {"value": "12345678901.12345678", "count": 2, "items": ["1.2E-20", None]}),
    ],
)
def test_http_response_decimals_in_cli_evidence_and_mcp(environment, profile_setting, expected):
    profile = environment["profile"]
    profile.write_text(profile_setting + profile.read_text())
    registry = environment["registry"]
    document = json.loads(registry.read_text())
    document["operations"][1]["config"]["path"] = "/decimal"
    registry.write_text(json.dumps(document))
    directory = environment["run"]

    code, payload = invoke("invoke", "read", "--run-dir", str(directory))

    assert code == 0
    assert payload["result"]["body"] == expected
    assert type(payload["result"]["body"]["count"]) is int
    result = RunStore(directory).records()[0].result
    mcp_result = tool_result(result)
    assert mcp_result.structured_content["result"]["body"] == expected
    assert json.loads(mcp_result.content[0].text)["result"]["body"] == expected


@pytest.mark.parametrize("wire", ["number", "string"])
@pytest.mark.parametrize("source", ["param", "input-json", "input-file"])
def test_exact_cli_decimal_reaches_http_bytes_and_evidence(environment, tmp_path, source, wire):
    catalog = environment["registry"]
    document = json.loads(catalog.read_text())
    document["operations"][0]["parameters"]["amount"] = {
        "type": "number",
        "location": "body",
        "required": True,
        "decimal": {"precision": 18, "scale": 9, "wire": wire},
    }
    catalog.write_text(json.dumps(document))
    value = "123456789.123456789"
    raw = json.dumps({"amount": value})
    path = tmp_path / "input.json"
    path.write_text(raw)
    argument = {"param": f'amount="{value}"', "input-json": raw, "input-file": str(path)}[source]
    args = [f"--{source}", argument]
    planned = invoke("plan", "create", *args)[1]
    assert planned["result"]["input"] == {"amount": value} and not environment["calls"]
    directory = environment["run"]
    code, result = invoke("invoke", "create", *args, "--run-dir", str(directory), "--allow-mutation")
    assert code == 0 and result["schema_version"] == "1.0"
    (request,) = environment["calls"]
    number = value if wire == "number" else json.dumps(value)
    assert request.content == ('{"amount":' + number + "}").encode()
    assert request.headers["content-type"] == "application/json"
    (saved,) = RunStore(directory).records()
    assert saved.requested_input == saved.input == planned["result"]["input"]


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1.234", "1000", "1e-50", 0.1, 1, True, None])
def test_invalid_decimal_is_not_dispatched(environment, value):
    catalog = environment["registry"]
    document = json.loads(catalog.read_text())
    document["operations"][0]["parameters"]["amount"] = {
        "type": "number",
        "location": "body",
        "decimal": {"precision": 5, "scale": 2, "wire": "number"},
    }
    catalog.write_text(json.dumps(document))
    code, result = invoke("invoke", "create", "--input-json", json.dumps({"amount": value}), "--allow-mutation")
    assert code == 2 and result["error"]["code"] == "INVALID_PARAM"
    assert result["error"]["execution_outcome"] == "not_sent" and not environment["calls"]


def test_plan_validates_mutation_without_io_or_authorization(environment):
    code, payload = invoke("plan", "create", "--input-json", '{"amount":"1.25"}')
    assert code == 0
    assert payload["result"]["input"] == {"amount": 1.25}
    assert payload["result"]["safety"]["requiredFlag"] == "--allow-mutation"
    assert payload["result"]["network_checked"] is False
    invalid, error = invoke("plan", "create", "--param", "amount=-1")
    assert invalid == 2 and error["error"]["code"] == "INVALID_PARAM"
    assert environment["calls"] == []


@pytest.mark.parametrize("command", ["plan", "invoke"])
@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        (["--input-json", "{"], "INVALID_INPUT_JSON"),
        (["--input-json", "[]"], "INVALID_INPUT_JSON"),
        (["--param", "amount=1", "-p", "amount=2"], "DUPLICATE_PARAM"),
        (["--input-json", '{"amount": 1}', "--param", "amount=2"], "DUPLICATE_PARAM"),
        (["--param", "amount"], "INVALID_PARAM"),
    ],
)
def test_invalid_cli_input_exits_before_dispatch(environment, command, arguments, error):
    code, result = invoke(command, "create", *arguments, "--output", "json")
    assert code == 2 and result["error"]["code"] == error
    assert not environment["calls"]


def test_repeated_flags_and_file_input_survive_plan_invoke_and_run_show(environment, tmp_path):
    catalog = environment["registry"]
    document = json.loads(catalog.read_text())
    document["operations"][0]["parameters"]["note"] = {"type": "string", "location": "body"}
    catalog.write_text(json.dumps(document))
    values = {"amount": 2, "note": "fixture"}
    code, plan = invoke("plan", "create", "--param", "amount=2", "-p", "note=fixture")
    assert code == 0 and plan["result"]["input"] == values
    path = tmp_path / "inputs.json"
    path.write_text(json.dumps(values))
    code, blocked = invoke("invoke", "create", "--input-file", str(path))
    assert code == 7 and blocked["error"]["code"] == "MUTATION_BLOCKED"
    assert not environment["calls"]
    journal = ["--run-dir", str(environment["run"])]
    code, result = invoke("invoke", "create", "--input-file", str(path), "--allow-mutation", *journal)
    assert code == 0 and len(environment["calls"]) == 1
    code, restored = invoke("run", "show", *journal, "--full")
    assert code == 0 and restored["result"]["pending_count"] == 0
    (attempt,) = restored["result"]["attempts"]
    assert attempt["input"] == values and attempt["result"]["run_id"] == result["run_id"]


def test_input_file_and_stdin_share_validation_and_reject_duplicates(environment, tmp_path):
    file = tmp_path / "input.json"
    file.write_text('{"amount": 1}')
    assert invoke("plan", "create", "--input-file", str(file))[0] == 0
    assert invoke("plan", "create", "--input-file", "-", input='{"amount": 2}')[0] == 0
    assert invoke("plan", "create", "--input-file", str(file), "--param", "amount=2")[0] == 2
    assert invoke("plan", "create", "--input-file", str(file), "--input-json", "{}")[0] == 2
    file.write_text("[1]")
    assert invoke("plan", "create", "--input-file", str(file))[1]["error"]["code"] == "INPUT_FILE_INVALID"
    assert not environment["calls"]


def test_journal_saves_input_before_mutation_and_restores_sanitized_result(environment):
    directory = environment["run"]
    code, result = invoke("invoke", "create", "--param", "amount=2", "--run-dir", str(directory), "--allow-mutation")
    assert code == 0 and len(environment["calls"]) == 1
    assert result["result"]["body"]["password"] == "***"
    assert len(result["evidence"]) == 1
    stored = RunStore(directory).records()
    assert len(stored) == 1 and stored[0].input == {"amount": 2}
    assert stored[0].started_at <= stored[0].result.started_at
    assert stored[0].result.run_id == result["run_id"]
    assert "canary-secret" not in Path(result["evidence"][0]).read_text()
    restored = invoke("run", "show", "--run-dir", str(directory))[1]["result"]
    assert restored["pending_count"] == 0
    assert restored["attempts"][0]["input"] == {"amount": 2}
    assert len(environment["calls"]) == 1


def test_cli_prepares_input_once_and_records_both_views_before_dispatch(environment, monkeypatch):
    directory = environment["run"]
    profile = environment["profile"]
    profile.write_text(profile.read_text() + 'defaults: {warehouse: "7"}\n')
    registry = environment["registry"]
    document = json.loads(registry.read_text())
    document["operations"][0]["parameters"] = {
        "quantity": {"type": "integer", "default": 3, "minimum": 1, "location": "body"},
        "warehouse": {"type": "integer", "location": "body"},
        "note": {"type": "string", "location": "body"},
    }
    registry.write_text(json.dumps(document))
    validations, pending = [], []

    class Handler(HttpOperationHandler):
        def validate_input(self, plan, params):
            validations.append(dict(params))

        def redact_input(self, plan, params):
            params["note"] = "***"
            return params

        async def execute(self, plan, params, context):
            pending.append(RunStore(directory).records()[-1])
            return await super().execute(plan, params, context)

    monkeypatch.setattr("qa_runtime.handlers.http.HttpOperationHandler", Handler)
    args = ["invoke", "create", "--allow-mutation", "--run-dir", str(directory), "--input-json"]
    for extra in ({}, {"quantity": "3"}):
        assert invoke(*args, json.dumps({"note": "private-note", **extra}))[0] == 0
    rejected = invoke(*args, '{"quantity":0}')[1]
    assert rejected["error"]["code"] == "INVALID_PARAM" and rejected["error"]["execution_outcome"] == "not_sent"
    assert validations == [{"quantity": 3, "warehouse": 7, "note": "private-note"}] * 2
    assert [json.loads(request.content) for request in environment["calls"]] == validations
    assert all(item.result is None for item in pending)
    shown = invoke("run", "show", "--run-dir", str(directory), "--full")[1]["result"]["attempts"]
    assert [item.requested_input for item in pending] == [{"note": "***"}, {"note": "***", "quantity": "3"}]
    assert [item["requested_input"] for item in shown] == [item.requested_input for item in pending]
    assert [item["input"] for item in shown] == [{"quantity": 3, "warehouse": 7, "note": "***"}] * 2
    assert [item.input for item in pending] == [item["input"] for item in shown]
    assert "private-note" not in json.dumps(shown)
    code, planned = invoke("plan", "create", "--input-json", '{"note":"private-note"}')
    assert code == 0 and planned["result"]["input"]["note"] == "***"
    assert "private-note" not in json.dumps(planned)


def test_scope_mismatch_stops_next_mutation_before_io(environment):
    directory = str(environment["run"])
    assert invoke("run", "init", "--run-dir", directory)[0] == 0
    document = json.loads(environment["registry"].read_text())
    document["operations"][0]["config"]["path"] = "/another-action"
    environment["registry"].write_text(json.dumps(document))
    code, error = invoke("invoke", "create", "--param", "amount=2", "--run-dir", directory, "--allow-mutation")
    assert code == 2 and error["error"]["code"] == "EVIDENCE_SCOPE_MISMATCH"
    assert not environment["calls"]


def test_oversized_journal_input_prevents_mutation(environment, monkeypatch):
    monkeypatch.setattr("qa_runtime.evidence.MAX_EVIDENCE_BYTES", 2048)
    registry = environment["registry"]
    document = json.loads(registry.read_text())
    document["operations"][0]["parameters"]["note"] = {"type": "string", "location": "body"}
    registry.write_text(json.dumps(document))
    code, result = invoke(
        "invoke",
        "create",
        "--input-json",
        json.dumps({"amount": 2, "note": "🐈" * 600}),
        "--run-dir",
        str(environment["run"]),
        "--allow-mutation",
    )
    assert code == 2 and result["error"]["code"] == "EVIDENCE_INPUT_TOO_LARGE"
    assert result["error"]["execution_outcome"] == "not_sent"
    assert not environment["calls"] and not RunStore(environment["run"]).records()


def test_run_show_identifies_oversized_entries_separately(environment, monkeypatch):
    monkeypatch.setattr("qa_runtime.evidence.MAX_EVIDENCE_BYTES", 4096)
    directory = environment["run"]
    assert invoke("invoke", "read", "--run-dir", str(directory))[0] == 0
    store = RunStore(directory)
    bad = store.begin("read", {})
    (directory / f"{bad.attempt_id}.json").write_text("x" * 4097)
    code, result = invoke("run", "show", "--run-dir", str(directory))
    assert code == 0 and result["result"]["oversized_attempts"] == [bad.attempt_id]
    assert len(result["result"]["attempts"]) == 1 and result["result"]["pending_count"] == 0
    assert len(environment["calls"]) == 1


def test_failed_evidence_finish_preserves_outcome_and_pending_attempt(environment, monkeypatch):
    def fail(*args):
        raise RuntimeFailure(ExitCode.ENVIRONMENT_UNAVAILABLE, "EVIDENCE_UNAVAILABLE", "write failed")

    monkeypatch.setattr(RunStore, "finish", fail)
    code, result = invoke(
        "invoke",
        "create",
        "--param",
        "amount=2",
        "--run-dir",
        str(environment["run"]),
        "--allow-mutation",
    )
    assert code == 0 and result["result"]["body"]["id"] == "saved-id"
    assert result["evidence"] == [] and result["warnings"]
    assert len(environment["calls"]) == 1
    assert RunStore(environment["run"]).records()[0].result is None


def test_doctor_defaults_to_offline_and_never_probes_mutation(environment):
    code, result = invoke("doctor", "create")
    assert code == 0 and result["result"]["network_checked"] is False
    assert invoke("doctor", "create", "--network", "--param", "amount=2")[0] == 7
    assert not environment["calls"]
    assert invoke("doctor", "read", "--network")[0] == 0
    assert len(environment["calls"]) == 1


def test_removed_check_command_does_not_execute_io(environment):
    code, result = invoke("check", "sample")
    assert code == 2
    assert result["error"]["source"] == "cli"
    assert not environment["calls"]


@pytest.mark.parametrize("document", [{"result": [1]}, {"schema_version": "qa.evidence/v1", "result": "bad"}])
def test_malformed_checkpoint_wrapper_is_input_error(environment, tmp_path, document):
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(json.dumps(document))
    code, result = invoke("plan", "read", "--after-cursor", str(checkpoint))
    assert code == 2 and result["error"]["code"] == "INPUT_FILE_INVALID"
    assert not environment["calls"]


def test_journal_uses_exact_compiled_snapshot_when_registry_file_changes(environment, monkeypatch):
    original_load = OperationRegistry.load
    loads = []

    def load(paths):
        registry = original_load(paths)
        loads.append(registry)
        document = json.loads(environment["registry"].read_text())
        document["operations"][0]["config"]["path"] = "/changed-after-load"
        environment["registry"].write_text(json.dumps(document))
        return registry

    monkeypatch.setattr(OperationRegistry, "load", load)
    code, result = invoke(
        "invoke", "create", "--param", "amount=2", "--allow-mutation", "--run-dir", str(environment["run"])
    )
    assert code == 0 and result["status"] == "success"
    assert len(loads) == 1
    assert environment["calls"][0].url.path == "/create"
    from qa_runtime.evidence import content_digest

    expected = content_digest([op.model_dump(mode="json", by_alias=True) for op in loads[0].operations()])
    assert RunStore(environment["run"]).manifest().scope.registry_digest == expected


def test_completed_result_is_durable_before_cleanup_cancellation(environment, monkeypatch):
    async def cancelled_cleanup(self):
        records = RunStore(environment["run"]).records()
        assert len(records) == 1 and records[0].result.status.value == "success"
        raise asyncio.CancelledError()

    monkeypatch.setattr(QaRuntime, "aclose", cancelled_cleanup)
    with pytest.raises(asyncio.CancelledError):
        CliRunner().invoke(app, ["invoke", "read", "--run-dir", str(environment["run"])])
    saved = RunStore(environment["run"]).records()[0]
    assert saved.result is not None and saved.result.exit_code == 0


def test_hanging_cleanup_is_bounded_and_cannot_erase_known_outcome(environment, monkeypatch):
    async def hanging_cleanup(self):
        await anyio.sleep_forever()

    monkeypatch.setattr(QaRuntime, "aclose", hanging_cleanup)
    monkeypatch.setattr("qa_runtime.execution._CLEANUP_TIMEOUT_SECONDS", 0.01)
    code, result = invoke("invoke", "read", "--run-dir", str(environment["run"]))
    assert code == 0 and result["warnings"]
    assert RunStore(environment["run"]).records()[0].result.exit_code == 0
