"""Exercise real journal/transport boundaries with local, synthetic endpoints."""

import json
import sys

import pytest

from examples.autonomous.decision_lab import Script, access
from examples.autonomous.orders_cycle import review
from qa_autonomous.adapters.codex import Codex, _parse
from qa_autonomous.adapters.cycles import SQLiteCycles
from qa_autonomous.adapters.pilot import Pilot, Read
from qa_autonomous.feature.cycle import drive
from qa_autonomous.feature.cycle_state import Request
from qa_autonomous.feature.design import vectors
from qa_autonomous.feature.supervisor import Supervisor
from qa_autonomous.sdk.completion import Prompt
from qa_autonomous.sdk.messages import digest
from qa_runtime.api import AgentQit
from qa_runtime.errors import RuntimeFailure
from qa_runtime.models import HttpResult

PROMPT = Prompt(instructions="Select one", data='{"task":"Review"}', output_schema='{"type":"object"}')


@pytest.mark.anyio
async def test_cli_transport_with_isolated_peer(tmp_path, monkeypatch):
    executable = tmp_path / "peer"
    executable.write_text(
        f"#!{sys.executable}\n"
        + """
import json,os,sys
from pathlib import Path
if sys.argv[1]=="--version":
    print("codex-cli example")
    sys.exit(0)
if sys.argv[1:]==["login","status"]:
    print("Logged in using ChatGPT",file=sys.stderr)
    sys.exit(0)
args=sys.argv
assert 'forced_login_method="chatgpt"' in args
assert os.environ["HTTPS_PROXY"]=="http://routing.invalid:8443"
assert os.environ["NO_PROXY"]=="localhost"
assert os.environ["SSL_CERT_FILE"]=="trusted.pem"
assert "CODEX_API_KEY" not in os.environ and "OPENAI_BASE_URL" not in os.environ
assert args[1]=="exec" and "--json" in args and "--ephemeral" in args
assert args[args.index("--sandbox")+1]=="read-only"
assert "OPENAI_API_KEY" not in os.environ and "CUSTOM_SECRET" not in os.environ
assert "--ignore-user-config" in args and "shell_tool" in args
assert json.loads(Path(args[args.index("--output-schema")+1]).read_text())=={"type":"object"}
assert json.loads(sys.stdin.read().splitlines()[-1])=={"task":"Review"}
print(json.dumps({"type":"thread.started","thread_id":"demo"}))
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"answer"}}))
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":12,"output_tokens":5}}))
"""
    )
    executable.chmod(0o700)
    monkeypatch.setenv("HTTPS_PROXY", "http://routing.invalid:8443")
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("SSL_CERT_FILE", "trusted.pem")
    monkeypatch.setenv("CODEX_API_KEY", "synthetic")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://alternate.invalid")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.setenv("CUSTOM_SECRET", "synthetic")
    provider = Codex(executable, model="example", version="codex-cli example")
    result = await provider.complete(PROMPT)
    assert result.usage.total == 17 and result.prompt == digest(PROMPT) and result.answer == "answer"
    with pytest.raises(RuntimeFailure) as exc:
        await Codex(executable, model="example", version="changed").complete(PROMPT)
    assert exc.value.code == "PROVIDER_CHANGED"


@pytest.mark.parametrize(
    "event",
    [
        {"type": "item.started", "item": {"type": "command_execution"}},
        {"type": "turn.failed"},
        {"type": "thread.started"},
    ],
)
def test_provider_failure_is_closed(event):
    with pytest.raises(RuntimeFailure):
        _parse([json.dumps(event).encode()], PROMPT)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["ok", "disabled", "revoked", "catalog", "input", "environment", "unrelated"])
async def test_read_only_pilot(tmp_path, mode):
    files = {
        "agentqit.yaml": {"apiVersion": "agentqit/v1", "name": "credits", "registry": ["operations.yaml"]},
        "profile.yaml": {
            "environment": "dev" if mode == "environment" else "qa",
            "services": {"credits": {"baseUrl": "https://credits.invalid", "retryUnauthorized": False}},
        },
        "operations.yaml": {
            "apiVersion": "qa.runtime/v1",
            "kind": "OperationRegistry",
            "operations": [
                {
                    "id": "service.eligible",
                    "purpose": "Check one balance",
                    "config": {"service": "credits", "method": "GET", "path": "/access"},
                    "parameters": {"credits": {"type": "integer", "required": True, "location": "query"}},
                }
            ],
        },
    }
    for name, config in files.items():
        (tmp_path / name).write_text(json.dumps(config))

    calls = []

    class Port:
        async def send(self, request, context):
            assert request.method == "GET"
            calls.append(request)
            value = int(request.query["credits"])
            return HttpResult(
                status_code=200, body={"eligible": value >= 10, "credits": 0 if mode == "unrelated" else value}
            )

        async def aclose(self):
            pass

    async with AgentQit(tmp_path, http_factory=Port) as client:
        trial = access(10, "PASS")
        profile = trial.profile
        check = profile.checks[0]
        if mode != "catalog":
            sha = digest(await client.describe(check.binding.operation))
            binding = check.binding.model_copy(update={"definition_sha256": sha})
            profile = profile.model_copy(update={"checks": (check.model_copy(update={"binding": binding}),)})

        def read(vector):
            balance = vector.values[0].value

            def project(body):
                if body["credits"] != balance:
                    raise ValueError("wrong subject")
                return body["eligible"]

            return Read("eligible", vector.key, {"credits": balance}, project)

        reads = tuple(read(v) for v in vectors(profile.feature.objectives[0]))
        checks = 0

        def enabled():
            nonlocal checks
            checks += 1
            return mode != "disabled" and not (mode == "revoked" and checks > 1)

        pilot = Pilot(client, profile, reads, enabled=enabled)
        if mode == "input":
            for r in reads:
                r.inputs["credits"] = 100
        store = SQLiteCycles(tmp_path / "runs.db")
        req = Request(schema="qa.cycle/v1", project=profile.project, goal=profile.feature.key, request_id="pilot")
        result = await drive(store, req, profile, pilot.read, review, supervisor=Supervisor(trial.task, Script()))
        if mode == "ok":
            assert result.snapshot()["verdict"] == "PASS", result.flow.audit.gaps
            assert len(calls) == 3
            report = await store.report(profile.project, "pilot")
            for entry in report["report"]["journal"]:
                assert entry["source_attempt"] in report["markdown"] and entry["source_session"] in report["markdown"]
        else:
            assert result.snapshot()["verdict"] == "INCONCLUSIVE" and not result.samples
            if mode != "unrelated":
                assert not calls


@pytest.mark.anyio
@pytest.mark.parametrize("login", ["Not logged in", "Logged in using an API key", "Logged in using ChatGPT"])
async def test_codex_refuses_key_login_and_reports_expired_session(tmp_path, login):
    executable = tmp_path / "peer"
    sent = tmp_path / "sent"
    executable.write_text(f"""#!{sys.executable}
import json,sys
from pathlib import Path
if sys.argv[1]=="--version":
    print("example")
elif sys.argv[1:]==["login","status"]:
    print({login!r},file=sys.stderr)
else:
    Path({str(sent)!r}).touch()
    print(json.dumps(dict(type="turn.failed",error=dict(message="Please sign in again. private-example"))))
    sys.exit(1)
""")
    executable.chmod(0o700)
    with pytest.raises(RuntimeFailure) as failure:
        await Codex(executable, model="example", version="example").complete(PROMPT)
    assert failure.value.code == "MODEL_LOGIN_REQUIRED"
    assert "private-example" not in str(failure.value)
    assert sent.exists() == (login == "Logged in using ChatGPT")


def test_unsupported_subscription_model():
    event = {"type": "error", "message": "The 'demo' model is not supported when using Codex with a ChatGPT account."}
    with pytest.raises(RuntimeFailure) as exc:
        _parse([json.dumps(event).encode()], PROMPT)
    assert exc.value.code == "MODEL_UNSUPPORTED"
