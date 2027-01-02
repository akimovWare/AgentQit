"""Create a role-neutral, offline workspace from a local OpenAPI project."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.openapi_import import OpenApiDraft, compile_draft, read_openapi, registry_yaml
from qa_runtime.workspace import Workspace, WorkspaceManifest

_NAMES = {f"{stem}.{ext}" for stem in ("openapi", "swagger") for ext in ("yaml", "yml", "json")}
_IGNORE = {"node_modules", "vendor", "build", "dist", "target", "venv", "__pycache__"}


def _invalid(code: str, message: str, **details) -> RuntimeFailure:
    return RuntimeFailure(ExitCode.INVALID_INPUT, code, message, source="authoring", details=details or None)


def _contract(source: Path) -> Path:
    if source.is_file():
        return source
    if not source.is_dir():
        raise _invalid("PROJECT_SOURCE_INVALID", "Supply a local project directory or an OpenAPI file")

    def fail(error):
        raise error

    candidates = []
    for folder, dirs, files in os.walk(source, onerror=fail):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORE and not d.startswith("."))
        for name in sorted(files):
            if name.lower() in _NAMES:
                path = Path(folder) / name
                if not path.is_symlink() and path.is_file():
                    candidates.append(path)
    if len(candidates) != 1:
        raise _invalid(
            "PROJECT_CONTRACT_REQUIRED",
            "Select one OpenAPI file explicitly with --source",
            candidates=[p.relative_to(source).as_posix() for p in candidates],
        )
    return candidates[0]


def _prefix(draft: OpenApiDraft, selected: list[dict], explicit: str | None) -> str:
    """Retain a static path only. Contract hosts never become workspace targets."""
    error = _invalid("PROJECT_BASE_PATH_REQUIRED", "Specify one reviewed static --base-path, or / for the root")
    if explicit is not None:
        path = explicit
    else:
        if any(op["serverOverride"] for op in selected):
            raise error
        servers = draft.document.get("servers", [])
        if not isinstance(servers, list) or len(servers) > 1:
            raise error
        if not servers:
            return ""
        server = servers[0]
        if not isinstance(server, dict) or server.get("variables"):
            raise error
        url = server.get("url")
        if not isinstance(url, str) or not url or "{" in url or "}" in url or any(c.isspace() for c in url):
            raise error
        try:
            parsed = urlsplit(url)
        except ValueError:
            raise error from None
        if (
            parsed.scheme not in {"http", "https", ""}
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or (parsed.scheme and not parsed.hostname)
        ):
            raise error
        path = parsed.path or "/"
    if not re.fullmatch(r"(/[a-zA-Z0-9._~-]+)*/?", path) or not path or {".", ".."} & set(path.split("/")):
        raise error
    return path.rstrip("/")


def _references(schema: Any) -> list[str]:
    """Index local schema relationships without expanding references, examples or arbitrary data."""
    pending = [schema]
    seen = set()
    names = set()
    while pending:
        node = pending.pop()
        if not isinstance(node, dict) or id(node) in seen:
            continue
        seen.add(id(node))
        ref = node.get("$ref")
        if isinstance(ref, str) and re.fullmatch(r"#/components/schemas/[A-Za-z0-9._-]+", ref):
            names.add(ref.rsplit("/", 1)[1])
        properties = node.get("properties")
        if isinstance(properties, dict):
            pending.extend(properties.values())
        pending.append(node.get("items"))
        for key in ("allOf", "oneOf", "anyOf"):
            if isinstance(node.get(key), list):
                pending.extend(node[key])
    return sorted(names)


def _shapes(draft: OpenApiDraft, ids: set[str]) -> dict:
    """Review hints only. No QA expectations or inferred business rules."""
    roots = {}
    for op in sorted(ids):
        types = set()
        for status, response in draft.responses.get(op, {}).items():
            if not re.fullmatch(r"2\d\d", str(status)) or not isinstance(response, dict):
                continue
            content = response.get("content")
            media = content.get("application/json") if isinstance(content, dict) else None
            if isinstance(media, dict):
                types.update(_references(media.get("schema")))
        roots[op] = sorted(types)
    components = draft.document.get("components")
    schemas = components.get("schemas") if isinstance(components, dict) else None
    links = {}
    pending = {ref for refs in roots.values() for ref in refs}
    while pending:
        name = pending.pop()
        schema = schemas.get(name) if isinstance(schemas, dict) else None
        links[name] = _references(schema) if isinstance(schema, dict) else None
        pending.update(ref for ref in links[name] or () if ref not in links)
    return {"jsonResponseRefs": roots, "schemaLinks": dict(sorted(links.items()))}


def _write(directory: Path, files: dict[str, str]) -> None:
    # Reserve exclusively. On failure unwind only files this call created.
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    except FileExistsError:
        raise _invalid("WORKSPACE_EXISTS", "Choose a new workspace directory") from None
    with ExitStack() as rollback:
        rollback.callback(directory.rmdir)
        for name, content in files.items():
            target = directory / name
            with target.open("x", encoding="utf-8") as stream:
                rollback.callback(target.unlink)
                stream.write(content)
        workspace = Workspace.load(directory, env={})
        compile_draft(workspace.registry, workspace.profile)
        rollback.pop_all()


def onboard_project(
    source: Path,
    directory: Path,
    name: str,
    *,
    operations: Sequence[str] = (),
    contract_root: Path | None = None,
    base_path: str | None = None,
) -> dict[str, Any]:
    """Create and compile a new GET-only workspace. Never connect, install code or read credentials."""
    try:
        directory = directory.expanduser().absolute()
        if directory.exists() or directory.is_symlink():
            raise _invalid("WORKSPACE_EXISTS", "Choose a new workspace directory")
        manifest = WorkspaceManifest(apiVersion="agentqit/v1", name=name, registry=[Path("operations.yaml")])
        source = source.expanduser()
        contract = _contract(source)
        draft = read_openapi(contract, name, contract_root=contract_root)
        available = {op["operationId"] for op in draft.imported if op["method"] == "GET"}
        requested = set(operations)
        if isinstance(operations, str) or len(requested) != len(operations) or requested - available:
            raise _invalid(
                "PROJECT_SELECTION_INVALID",
                "Select distinct supported GET operation IDs",
                unavailable=sorted(requested - available),
                skipped=draft.skipped,
            )
        ids = requested or available
        if not ids:
            raise _invalid("PROJECT_NO_READS", "No supported GET operations were found", skipped=draft.skipped)
        selected = [op for op in draft.imported if op["operationId"] in ids]
        prefix = _prefix(draft, selected, base_path)
        profile = {"environment": "unconfigured", "services": {name: {"baseUrl": "https://api.invalid" + prefix}}}
        catalog = registry_yaml([op for op in draft.operations if op.id in ids])
        root = source.resolve() if source.is_dir() else contract.resolve().parent
        if contract_root is not None:
            root = contract_root.expanduser().resolve()
        report = {
            "name": name,
            "provenance": "unverified",
            "contract": contract.resolve().relative_to(root).as_posix(),
            "sources": {p.relative_to(root).as_posix(): h for p, h in sorted(draft.sources.items())},
            "basePath": prefix or "/",
            "selected": sorted(ids),
            "authReview": [op["operationId"] for op in selected if op["requiresAuth"]],
            "excluded": [op["operationId"] for op in draft.imported if op["operationId"] not in ids],
            "skipped": draft.skipped,
            **_shapes(draft, ids),
            "review": [
                "Verify the contract revision, selected operations, parameters and response projections.",
                "Review skipped and excluded operations and incomplete schema links.",
                "Confirm endpoint, base path, access scope, credentials and TLS before any authorized use.",
            ],
        }
        _write(
            directory,
            {
                "operations.yaml": catalog,
                "profile.yaml": yaml.safe_dump(profile),
                "onboarding.json": json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                ".gitignore": ".agentqit/\n.env\nplaywright/.auth/\n",
                "agentqit.yaml": yaml.safe_dump(manifest.model_dump(mode="json", by_alias=True, exclude_unset=True)),
            },
        )
        return {
            "directory": str(directory),
            "name": name,
            "selected": sorted(ids),
            "basePath": report["basePath"],
            "excludedCount": len(report["excluded"]),
            "skippedCount": len(draft.skipped),
            "authReview": report["authReview"],
            "report": "onboarding.json",
            "compiled": True,
            "networkChecked": False,
            "reviewRequired": True,
        }
    except OSError:
        raise _invalid("PROJECT_IO_ERROR", "Cannot inspect the local project or create the new workspace") from None
    except (TypeError, ValueError, RecursionError):
        raise _invalid("PROJECT_INVALID", "Check the project name, contract and authoring options") from None
