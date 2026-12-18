"""Check wheel extras, HTTP execution and stdio in disposable environments outside the checkout."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import threading
from importlib.metadata import distributions, metadata
from pathlib import Path
from tempfile import TemporaryDirectory

SDK_PACKAGES = {
    "postgres": {"asyncpg"},
    "kafka": {"aiokafka", "pyjks"},
    "s3": {"botocore"},
    "protobuf": {"protobuf"},
    "browser": {"playwright"},
}
PROFILES = ("base", *SDK_PACKAGES, "postgres,kafka,s3,protobuf", "full")


def workspace(root: Path, origin: str) -> None:
    def write(name, payload):
        (root / name).write_text(json.dumps(payload), encoding="utf-8")

    write("agentqit.yaml", {"apiVersion": "agentqit/v1", "name": "mixed", "registry": ["operations.yaml"]})
    write(
        "profile.yaml",
        {
            "environment": "qa",
            "services": {"api": {"baseUrl": origin}},
            "databases": {
                "db": {"dsn": "postgresql://db.invalid/sample", "usernameRef": "db/user", "passwordRef": "db/pass"}
            },
            "kafka": {"events": {"bootstrapServers": ["events.invalid:9092"], "topics": {"items": "sample"}}},
            "s3": {
                "files": {
                    "endpoint": "https://files.invalid",
                    "region": "us-east-1",
                    "accessKeyRef": "files/key",
                    "secretKeyRef": "files/secret",
                }
            },
        },
    )
    write(
        "operations.yaml",
        {
            "apiVersion": "qa.runtime/v1",
            "kind": "OperationRegistry",
            "operations": [
                {"id": "read", "config": {"service": "api", "method": "GET", "path": "/api/orders"}},
                {"id": "postgres", "kind": "db-query", "config": {"database": "db", "statement": "SELECT 1"}},
                {"id": "kafka", "kind": "kafka-consume", "config": {"cluster": "events", "topicRef": "items"}},
                {"id": "s3", "kind": "s3", "config": {"storage": "files", "action": "list-buckets"}},
            ],
        },
    )


async def probe(profile: str, root: Path) -> dict:
    import qa_product_orders
    from mcp import Client, StdioServerParameters
    from qa_product_orders.demo import create_server
    from qa_product_orders.embedded import inspect_orders

    import qa_cli
    import qa_mcp
    import qa_runtime
    from qa_runtime.api import AgentQit

    assert sys.flags.isolated
    for module in (qa_cli, qa_runtime, qa_product_orders, qa_mcp):
        assert Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    assert set(metadata("agentqit").get_all("Provides-Extra")) == {*SDK_PACKAGES, "full"}
    selected = set(SDK_PACKAGES) if profile == "full" else set(profile.split(",")) - {"base"}
    packages = {dist.name.lower() for dist in distributions()}
    for name, requirements in SDK_PACKAGES.items():
        assert packages & requirements == (requirements if name in selected else set()), (profile, name)
    assert (await inspect_orders())["plan"]["network_checked"] is False
    server = create_server(0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        workspace(root, f"http://127.0.0.1:{server.server_port}")
        async with AgentQit(root, env={}) as client:
            assert (await client.search()).total == 4
            assert (await client.describe("read")).kind == "http"
            assert (await client.plan("read")).result["network_checked"] is False
            async with client.session() as session:
                result = await session.observe("read")
                assert result.exit_code == 0 and result.result["body"] == {"orders": []}, result
            for module in ("asyncpg", "aiokafka", "jks", "botocore", "google.protobuf", "playwright"):
                assert module not in sys.modules, (profile, module)
            for operation in ("postgres", "kafka", "s3"):
                plan = await client.plan(operation)
                if operation in selected:
                    assert plan.exit_code == 0, (profile, plan)
                else:
                    assert plan.exit_code == 4 and plan.error.code == "OPTIONAL_DEPENDENCY_UNAVAILABLE"
                    assert plan.error.execution_outcome == "not_sent"
                    assert f"agentqit[{operation}]" in plan.error.hint

        if "protobuf" in selected:
            from google.protobuf.descriptor_pb2 import FileDescriptorSet

            from qa_runtime.codecs.protobuf import DescriptorSetProtobufDecoder

            descriptor = FileDescriptorSet()
            schema = descriptor.file.add(name="example.proto", package="example", syntax="proto3")
            schema.message_type.add(name="Item")
            assert DescriptorSetProtobufDecoder(descriptor.SerializeToString(), "example.Item").decode(b"") == {}
        if "browser" in selected:
            from playwright.async_api import async_playwright

            assert callable(async_playwright)  # No browser download or launch.

        qa = Path(sys.executable).with_name("qa")
        result = subprocess.run(
            [qa, "workspace", "invoke", "read", "--workspace", root], capture_output=True, timeout=120
        )
        assert result.returncode == 0 and json.loads(result.stdout)["result"]["body"] == {"orders": []}
        if profile == "base":
            denied = subprocess.run(
                [qa, "workspace", "invoke", "postgres", "--workspace", root], capture_output=True, timeout=120
            )
            payload = json.loads(denied.stdout)
            assert not denied.stderr and denied.returncode == payload["exit_code"] == 4
            assert payload["error"]["code"] == "OPTIONAL_DEPENDENCY_UNAVAILABLE"
            assert payload["error"]["execution_outcome"] == "not_sent"
            assert "agentqit[postgres]" in payload["error"]["hint"]
        parameters = StdioServerParameters(
            command=str(qa.with_name("agentqit-mcp")),
            args=["--workspace", str(root)],
            cwd=root,
            env={"NO_PROXY": "127.0.0.1,localhost"},
        )
        async with Client(parameters, read_timeout_seconds=120) as mcp:
            response = await mcp.call_tool("observe_operation", {"operation_id": "read"})
            assert not response.is_error and response.structured_content["result"]["body"] == {"orders": []}
            if profile == "base":
                denied = await mcp.call_tool("observe_operation", {"operation_id": "s3"})
                assert denied.is_error and denied.structured_content["exit_code"] == 4
                error = denied.structured_content["error"]
                assert error["code"] == "OPTIONAL_DEPENDENCY_UNAVAILABLE" and error["execution_outcome"] == "not_sent"
                assert "agentqit[s3]" in error["hint"]
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)
    return {"profile": profile, "distributions": len(packages), "orders": True, "http_cli": True, "http_stdio": True}


def verify(wheel: Path, constraints: Path | None) -> list[dict]:
    script = Path(__file__).resolve()
    orders = script.parents[1] / "examples/orders"
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"}}
    # Only loopback is exercised in the probe. Keep installer proxy settings separate.
    local = {key: value for key, value in env.items() if key.lower() not in {"all_proxy", "http_proxy", "https_proxy"}}
    local.update(NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    reports = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        subprocess.run(["uv", "build", "--wheel", orders, "--out-dir", root], cwd=root, check=True, env=env)
        (plugin,) = root.glob("agentqit_orders-*.whl")
        for profile in PROFILES:
            with TemporaryDirectory(dir=root) as directory:
                prefix = Path(directory) / "env"
                python = prefix / "bin/python"
                subprocess.run(["uv", "venv", "--python", sys.executable, prefix], cwd=directory, check=True, env=env)
                extras = "" if profile == "base" else f"[{profile}]"
                requirement = f"agentqit{extras} @ {wheel.as_uri()}"
                pins = ["--constraints", constraints] if constraints else []
                subprocess.run(
                    ["uv", "pip", "install", "--python", python, *pins, requirement, plugin],
                    cwd=directory,
                    check=True,
                    env=env,
                )
                subprocess.run(["uv", "pip", "check", "--python", python], cwd=directory, check=True, env=env)
                result = subprocess.run(
                    [python, "-I", script, "--probe", profile],
                    cwd=directory,
                    check=True,
                    env=local,
                    timeout=300,
                    stdout=subprocess.PIPE,
                )
                reports.append(json.loads(result.stdout))
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--wheel", type=Path)
    mode.add_argument("--probe", choices=PROFILES, help=argparse.SUPPRESS)
    parser.add_argument("--constraints", type=Path)
    args = parser.parse_args()
    if args.probe:
        with TemporaryDirectory() as directory:
            print(json.dumps(asyncio.run(probe(args.probe, Path(directory)))))
    else:
        print(json.dumps(verify(args.wheel.resolve(), args.constraints.resolve() if args.constraints else None)))


if __name__ == "__main__":
    main()
