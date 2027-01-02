"""A resumable offline CLI lab with scripted choices and two synthetic GET operations."""

import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from qa_autonomous.adapters.investigation import Endpoint, investigate
from qa_autonomous.feature.collections import PageRules, PageWindow
from qa_autonomous.sdk.completion import Completion, Prompt, ProviderPin
from qa_autonomous.sdk.messages import Usage, canonical, digest
from qa_runtime.api import AgentQit
from qa_runtime.decisions import Limits
from qa_runtime.models import HttpResult

SETTINGS = Path(__file__).with_name("investigation.json")
CASES = ("match", "defect", "outage", "missing", "wrong", "transient", "both")


def approved(case):
    return PageRules(
        project="warehouse",
        build=case,
        rule="order-lines",
        revision="v1",
        requirement="Compare lines of order 41 across detail and page. Check page members in order and total count.",
        subject=41,
        members=(41, 52),
        ordered_members=True,
        window=PageWindow(number=0, size=2),
        total=120,
        children="lines",
        owner="orderId",
    )


class Port:
    def __init__(self, case):
        self.case = case
        self.calls = []

    async def send(self, request, context):
        assert request.method == "GET"
        page = request.url.endswith("/orders")
        self.calls.append("page" if page else "detail")
        if self.case == "outage":
            return HttpResult(status_code=503, body={"debug": "private-error"})
        lines = [{"id": 314, "orderId": 41}, {"id": 271, "orderId": 41}]
        record = {"id": 41, "lines": lines, "note": "untrusted-text"}
        if self.case == "both":
            record["lines"] = []
        if page:
            if self.case == "defect" or (self.case == "transient" and self.calls.count("page") == 1):
                record["lines"] = []
            elif self.case == "missing":
                del record["lines"]
            elif self.case == "wrong":
                lines[0]["orderId"] = 52
            record = {"page": 0, "size": 2, "content": [record, {"id": 52, "note": "unrelated"}], "totalElements": 120}
        return HttpResult(status_code=200, body=record)

    async def aclose(self):
        pass


class Script:
    pin = ProviderPin(provider="script", version="1", model="offline")

    def __init__(self):
        self.calls = []

    def choose(self, prompt: Prompt):
        data = json.loads(prompt.data)
        last = data["observations"][-1:]
        outstanding = [f for f in data["facts"] if f["state"] in {"open", "confirm"}]
        # Deliberate mistake. A single record cannot establish page membership.
        fact, action = "members", "detail"
        if refusal := data["refusal"]:
            fact = refusal["fact"]
            action = refusal["allowed"][0] if refusal["allowed"] else "finish"
        elif last:
            if outstanding:
                fact = outstanding[0]["fact"]
                action = (
                    "page"
                    if fact in {"members", "total"} or last[0]["action"] == "detail" or last[0]["status"] != 200
                    else "detail"
                )
            else:
                action = "finish"
        return {"fact": fact, "action": action, "rule": data["rule"]["id"], "refs": [o["ref"] for o in last]}

    async def complete(self, prompt):
        self.calls.append(prompt)
        return Completion(
            prompt=digest(prompt),
            answer=canonical(self.choose(prompt)).decode(),
            usage=Usage(input_tokens=15, output_tokens=5, meter_complete=True),
        )

    async def aclose(self):
        pass


def workspace(root):
    (root / "agentqit.yaml").write_text(
        json.dumps({"apiVersion": "agentqit/v1", "name": "warehouse", "registry": ["operations.yaml"]})
    )
    (root / "profile.yaml").write_text(
        json.dumps(
            {
                "environment": "qa",
                "services": {"warehouse": {"baseUrl": "https://warehouse.invalid", "retryUnauthorized": False}},
            }
        )
    )
    operations = [
        {
            "id": "orders." + name,
            "purpose": "Read order " + name,
            "config": {"service": "warehouse", "method": "GET", "path": path},
        }
        for name, path in (("detail", "/orders/41"), ("page", "/orders"))
    ]
    (root / "operations.yaml").write_text(
        json.dumps({"apiVersion": "qa.runtime/v1", "kind": "OperationRegistry", "operations": operations})
    )


async def run(*, state, request_id, rules, limits, port, provider, enabled=lambda: True, steps=None):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        workspace(root)
        async with AgentQit(root, http_factory=lambda: port) as client:

            async def endpoint(name):
                op = "orders." + name
                meta = (await client.describe(op)).model_dump(mode="json", by_alias=True)
                return Endpoint(operation=op, definition=digest(meta), inputs={})

            return await investigate(
                state=state,
                request_id=request_id,
                rules=rules,
                limits=limits,
                detail=await endpoint("detail"),
                page=await endpoint("page"),
                client=client,
                provider=provider,
                enabled=enabled,
                steps=steps,
            )


async def main(args):
    provider = Script()
    try:
        return await run(
            state=args.state,
            request_id=args.request_id,
            rules=approved(args.case),
            limits=Limits.model_validate_json(args.settings.read_bytes()),
            port=Port(args.case),
            provider=provider,
            steps=args.steps,
        )
    finally:
        await provider.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=SETTINGS)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--steps", type=int)
    parser.add_argument("--case", choices=CASES, default="match")
    print(asyncio.run(main(parser.parse_args())).model_dump_json(indent=2))
