from __future__ import annotations

import ast
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

from qa_runtime.security import SecretRedactor

SOURCE = Path(__file__).parents[2] / "src"


def imported_modules(text: str, package: str) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            names.add(module)
            # "from qa_cli import app" and "from . import app" can both import a module.
            names.update(f"{module}.{alias.name}" for alias in node.names)
    return names


def dependencies():
    for path in SOURCE.rglob("*.py"):
        module = ".".join(path.relative_to(SOURCE).with_suffix("").parts).removesuffix(".__init__")
        package = ".".join(path.parent.relative_to(SOURCE).parts)
        yield module, imported_modules(path.read_text(), package)


def test_import_scan_catches_nested_and_relative_entry_point_references():
    for statement in ("from . import app", "from qa_cli import app", "from .app import _helper", "import qa_cli.app"):
        assert "qa_cli.app" in imported_modules(f"def execute():\n    {statement}", "qa_cli")


def test_runtime_and_interface_import_boundaries():
    for module, imports in dependencies():
        roots = {name.split(".")[0] for name in imports}
        assert not any(root.startswith("qa_product_") for root in roots), module
        if module.split(".")[0] == "qa_runtime":
            assert not roots & {"qa_cli", "qa_mcp", "qa_autonomous"}, module
        if module.split(".")[0] == "qa_autonomous":
            assert not roots & {"qa_cli", "qa_mcp"}, module
        if module.split(".")[0] == "qa_mcp":
            assert not roots & {"qa_cli", "qa_autonomous"}, module
        assert "qa_cli.app" not in imports, module


def test_stage_projection_depends_only_on_journal_contracts():
    modules = dict(dependencies())
    projection = "qa_autonomous.sdk._stage_projection"
    assert projection in modules["qa_autonomous.sdk.stages"]
    assert modules[projection] & modules.keys() <= {"qa_autonomous.sdk.messages", "qa_autonomous.sdk.stage_contracts"}


def test_internal_import_graph_is_acyclic():
    modules = dict(dependencies())
    graph = {name: imports & modules.keys() for name, imports in modules.items()}
    # prepare() raises CycleError with the path, including imports inside functions.
    TopologicalSorter(graph).prepare()


def test_generic_auth_token_keys_are_redacted_recursively():
    assert SecretRedactor().redact({"teamAuthToken": "hidden", "nested": {"auth-token": "hidden"}}) == {
        "teamAuthToken": "***",
        "nested": {"auth-token": "***"},
    }


def test_python_consumer_plans_without_agent_or_interfaces(tmp_path):
    import subprocess
    import sys

    program = """
import asyncio
import sys


class RuntimeOnly:
    def find_spec(self, fullname, path, target=None):
        if fullname.split(".")[0] in {"qa_autonomous", "qa_cli", "qa_mcp"}:
            raise AssertionError(fullname)


sys.meta_path.insert(0, RuntimeOnly())
from qa_runtime.api import AgentQit, ResultStatus


async def main():
    async with AgentQit(sys.argv[1], env={}) as client:
        result = await client.plan("items.get", {"itemId": "sample"})
        assert result.status == ResultStatus.SUCCESS
        assert result.result["network_checked"] is False


asyncio.run(main())
"""
    manifest = SOURCE.parent / "tests/fixtures/compatibility/v1/agentqit.yaml"
    subprocess.run([sys.executable, "-I", "-c", program, str(manifest)], cwd=tmp_path, check=True, timeout=20)
