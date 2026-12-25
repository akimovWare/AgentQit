"""Check installed Python/CLI/MCP entry points, import origins, and synthetic UI/API behavior."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
from importlib.metadata import distributions, version
from pathlib import Path

import anyio
from mcp import Client, StdioServerParameters


def check_cli_surface(app, read_help, *, installed: bool = False) -> int:
    """Observe the command tree and representative --help text without terminal decoration."""
    from rich.text import Text
    from typer.main import get_command

    commands = {}

    def visit(command, path):
        with command.context_class(command, info_name=command.name) as context:
            params = command.get_params(context)
            commands[path] = [name for param in params for name in [*param.opts, *param.secondary_opts]]
        for name, child in getattr(command, "commands", {}).items():
            visit(child, f"{path} {name}")

    visit(get_command(app), "qa")
    baseline = Path(__file__).resolve().parents[1] / "tests/fixtures/compatibility/cli-v1.json"
    expected = json.loads(baseline.read_text())
    assert commands == expected["commands"], "Command names, arguments or options differ from cli-v1.json"
    for path, lines in expected["help"].items():
        text = Text.from_ansi(read_help([*path.split()[1:], "--help"])).plain
        # Rich can wrap descriptions at different widths in CI and interactive shells.
        content = " ".join(line.strip(" │") for line in text.splitlines() if not line.lstrip().startswith(("╭", "╰")))
        # Typer 0.29 renders boolean flag markers and list element types
        # differently from 0.27. Keep all other help tokens and option names exact.
        tokens = content.split()
        if installed:
            aliases = {"<list[str]>": "<str>", "<list[Path]>": "<path>"}
            tokens = [aliases.get(token, token) for token in tokens if token != "<bool>"]
        assert " ".join(tokens) == " ".join(lines), f"Unexpected help for {path}"
    return len(commands)


def installed_cli_surface() -> int:
    from qa_cli.app import app

    executable = Path(sys.executable).with_name("qa")
    env = {**os.environ, "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "120"}
    for name in ("PYTHONHOME", "PYTHONPATH", "FORCE_COLOR", "TERMINAL_WIDTH"):
        env.pop(name, None)

    def read_help(args):
        result = subprocess.run([executable, *args], text=True, capture_output=True, check=True, timeout=180, env=env)
        assert not result.stderr, result.stderr
        return result.stdout

    return check_cli_surface(app, read_help, installed=True)


async def command(*args, subprocess_check: bool = False, expected_error: tuple[int, str] | None = None) -> dict:
    def invoke():
        if subprocess_check:
            env = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
            completed = subprocess.run(
                [str(Path(sys.executable).parent / "qa"), *args],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
                env=env,
            )
            return completed.returncode, completed.stdout, completed.stderr
        from typer.testing import CliRunner

        from qa_cli.app import app

        completed = CliRunner().invoke(app, list(args), color=False)
        return completed.exit_code, completed.stdout, completed.stderr

    code, stdout, stderr = await anyio.to_thread.run_sync(invoke)
    assert not stderr and len(stdout.splitlines()) == 1, (args[0], code)
    payload = json.loads(stdout)
    assert payload["schema_version"] == "1.0" and payload["exit_code"] == code
    if expected_error is not None:
        assert (code, payload["error"]["code"]) == expected_error
        return payload["error"]
    assert code == 0, (args[0], code)
    return payload["result"]


async def tool(client, name, args):
    result = await client.call_tool(name, args)
    assert not result.is_error, result.structured_content
    return result.structured_content["result"]


def ci_transport_checks() -> dict:
    """Use the CI checkout's wheel, even when the clean install runs from RUNNER_TEMP."""
    checkout = os.environ.get("GITHUB_WORKSPACE")
    if os.environ.get("GITHUB_ACTIONS") != "true" or not checkout:
        return {}
    source = Path(__file__).resolve().parents[1]
    if source != Path(checkout).resolve():
        return {}
    packages = {item.name.lower() for item in distributions()}
    assert packages.isdisjoint({"asyncpg", "aiokafka", "pyjks", "botocore", "protobuf", "playwright"})
    status = {"minimal_install": True}
    if sys.platform == "linux" and sys.version_info[:2] == (3, 12):
        (wheel,) = (source / "dist").glob("agentqit-*.whl")
        completed = subprocess.run(
            [sys.executable, "-I", source / "tools/verify_transport_installs.py", "--wheel", wheel],
            check=True,
            stdout=subprocess.PIPE,
            timeout=900,
        )
        status["transport_profiles"] = json.loads(completed.stdout)
    return status


async def verify(output: Path, *, with_example: bool, browser: bool) -> dict:
    import qa_autonomous
    import qa_cli
    import qa_mcp
    import qa_runtime
    from qa_runtime import api

    origins = {
        module.__name__: str(Path(module.__file__).resolve())
        for module in [qa_runtime, api, qa_cli, qa_mcp, qa_autonomous]
    }
    assert all(Path(value).is_relative_to(Path(sys.prefix).resolve()) for value in origins.values())
    output.mkdir(parents=True, exist_ok=False)
    summary = {"installed_origins": origins, "source_fallback": False}
    summary["cli_paths"] = await anyio.to_thread.run_sync(installed_cli_surface)
    expected_version = f"AgentQit {version('agentqit')}"
    for executable in ["qa", "agentqit-mcp"]:
        result = await anyio.to_thread.run_sync(
            lambda executable=executable: subprocess.run(
                [str(Path(sys.executable).parent / executable), "--version"],
                capture_output=True,
                text=True,
                check=True,
                timeout=180,
            )
        )
        assert result.stdout.strip() == expected_version
    summary["version_commands"] = expected_version
    assert (await command("workspace", "schema"))["schema"]["properties"]["apiVersion"]["const"] == "agentqit/v1"
    assert "properties" in (await command("registry", "schema"))["schema"]
    expected = ["orders"] if with_example else []
    assert (await command("product", "list"))["products"] == expected
    await command(
        "invoke", "fixture", "--input-json", "{", subprocess_check=True, expected_error=(2, "INVALID_INPUT_JSON")
    )
    await command("invoke", "fixture", "--param", "a=1", "-p", "a=2", expected_error=(2, "DUPLICATE_PARAM"))
    plain = output / "plain"
    await command("workspace", "init", "--directory", str(plain), "--name", "installed")
    assert (await command("workspace", "plan", "items.list", "--workspace", str(plain), subprocess_check=True))[
        "network_checked"
    ] is False
    assert Path(api.__file__).with_name("py.typed").is_file()
    assert api.API_VERSION == "qa.python/v1"
    async with api.AgentQit(plain, env={}) as embedded:
        page = await embedded.search("items.list")
        item = await embedded.describe(page.operations[0].id)
        assert isinstance(item, api.OperationDefinition) and item.id == "items.list"
        plan = await embedded.plan(item.id)
        assert isinstance(plan, api.CommandResult) and plan.status == api.ResultStatus.SUCCESS
        assert plan.result["network_checked"] is False
        async with embedded.session() as session:
            assert (await session.evidence()).result["total"] == 0
        assert session.close_result.status == api.ResultStatus.SUCCESS
    summary["python_api"] = api.API_VERSION
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-I", "-m", "qa_mcp", "--workspace", str(plain)],
        cwd=output,
    )
    async with Client(parameters, read_timeout_seconds=180) as client:
        tool_names = {item.name for item in (await client.list_tools()).tools}
        assert len(tool_names) == 10 and "browser_action" not in tool_names
        summary["backend_tool_count"] = len(tool_names)
        assert (await tool(client, "plan_operation", {"operation_id": "items.list"}))["network_checked"] is False
    summary["stdio_plan"] = True
    if with_example:
        import qa_product_orders
        from qa_product_orders.embedded import inspect_orders

        origin = Path(qa_product_orders.__file__).resolve()
        assert origin.is_relative_to(Path(sys.prefix).resolve())
        summary["example_origin"] = str(origin)
        assert (await command("product", "validate", "--product", "orders"))["valid"] is True
        example = await inspect_orders()
        assert example["api"] == api.API_VERSION and example["operation"] == "orders.get"
        assert example["order_id"] == {"type": "string", "format": "uuid", "required": True}
        assert example["plan"]["network_checked"] is False
        summary["python_orders"] = example["operation"]
        # Verify product CLI inputs and denied dispatch with the installed catalog, offline.
        (output / "qa.yaml").write_text(
            "environment: qa\nservices:\n  orders:\n    baseUrl: https://orders.example.invalid\n"
        )
        scope = ["--product", "orders", "--profile", "qa", "--profiles-dir", str(output)]
        fields = {"title": "Sample", "idempotency-key": "fixture"}
        inputs = output / "inputs.json"
        inputs.write_text(json.dumps(fields))
        args = ["orders.create", *scope, "--input-file", str(inputs)]
        assert (await command("plan", *args))["input"] == fields
        await command("invoke", *args, expected_error=(7, "MUTATION_BLOCKED"))
        journal = ["--run-dir", str(output / "journal")]
        await command("run", "init", *scope, *journal)
        assert (await command("run", "show", *journal))["attempts"] == []
        summary["offline_product_cli"] = True
    if browser:
        assert with_example
        from qa_product_orders.demo import create_server

        fixture = output / "demo"
        fixture.mkdir()
        state_file = output / "synthetic-records.json"
        server = create_server(0, data_file=state_file)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        (fixture / "agentqit.yaml").write_text(
            json.dumps(
                {
                    "apiVersion": "agentqit/v1",
                    "name": "installed-orders",
                    "product": "orders",
                    "browser": {"allowedOrigins": [origin], "trace": True},
                }
            )
        )
        (fixture / "profile.yaml").write_text(
            json.dumps(
                {
                    "environment": "qa",
                    "services": {"orders": {"baseUrl": origin}},
                }
            )
        )
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-I", "-m", "qa_mcp", "--workspace", str(fixture), "--allow-mutation"],
            cwd=output,
            env={"NO_PROXY": "127.0.0.1,localhost"},
        )
        try:
            async with Client(parameters, read_timeout_seconds=180) as client:
                sid = (await tool(client, "open_session", {"browser": True}))["session_id"]
                await tool(
                    client,
                    "browser_action",
                    {
                        "session_id": sid,
                        "allow_mutation": True,
                        "command": {"action": "navigate", "url": origin},
                    },
                )
                observed = await tool(client, "observe_page", {"session_id": sid})
                field = next(item for item in observed["elements"] if item["name"].strip() == "Order title")
                await tool(
                    client,
                    "browser_action",
                    {
                        "session_id": sid,
                        "allow_mutation": True,
                        "command": {
                            "action": "fill",
                            "snapshot_id": observed["snapshot_id"],
                            "element_ref": field["ref"],
                            "value": "Installed wheel sample",
                        },
                    },
                )
                observed = await tool(client, "observe_page", {"session_id": sid})
                button = next(item for item in observed["elements"] if item["name"].strip() == "Create order")
                await tool(
                    client,
                    "browser_action",
                    {
                        "session_id": sid,
                        "allow_mutation": True,
                        "command": {
                            "action": "click",
                            "snapshot_id": observed["snapshot_id"],
                            "element_ref": button["ref"],
                        },
                    },
                )
                for _ in range(30):
                    result = await tool(client, "observe_operation", {"session_id": sid, "operation_id": "orders.list"})
                    if result["body"]["orders"]:
                        break
                    await anyio.sleep(0.05)
                order = result["body"]["orders"][0]
                assert order["title"] == "Installed wheel sample" and order["status"] == "CREATED"
                await tool(client, "screenshot", {"session_id": sid})
                closed = await tool(client, "close_session", {"session_id": sid})
                assert any(item["media_type"] == "application/zip" for item in closed["artifacts"])
                summary["browser"] = {
                    "session_id": sid,
                    "order": order,
                    "artifacts": closed["artifacts"],
                    "journal": closed["journal"],
                }
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)
    if not with_example and not browser:
        summary.update(await anyio.to_thread.run_sync(ci_transport_checks))
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    (output / "summary.json").chmod(0o600)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--with-example", action="store_true")
    parser.add_argument("--browser", action="store_true")
    args = parser.parse_args()
    if Path.cwd().name == "agentqit":
        raise SystemExit("Run this check outside the source checkout")

    async def execute():
        with anyio.fail_after(900):
            return await verify(args.output.resolve(), with_example=args.with_example, browser=args.browser)

    print(json.dumps(anyio.run(execute)))


if __name__ == "__main__":
    main()
