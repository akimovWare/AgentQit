"""Manage independent QA runs. The existing journal commands retain their meaning."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Coroutine
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

import typer
from pydantic import ValidationError

from qa_autonomous.adapters.local import Brief, Observatory, load_profile, make_plan, read_brief, require_demo
from qa_autonomous.adapters.sqlite import SQLiteStore
from qa_autonomous.core.engine import Runner, cancel, new_run
from qa_autonomous.core.state import TERMINAL, Run
from qa_autonomous.sdk.messages import digest, rejected, utc_now
from qa_cli.results import failure_result, finish_command, internal_failure, local_success
from qa_cli.settings import Settings
from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure

auto_app = typer.Typer(help="Manage evidence-based QA runs. Local profiles use a synthetic observatory.")
DEFAULT_DB = Path(".agentqit/autonomous.sqlite3")
StateOption = Annotated[Path, typer.Option("--state", help="Private local state database.")]
Output = Annotated[str | None, typer.Option("--output")]
Profiles = Annotated[Path | None, typer.Option("--profiles-dir")]
Steps = Annotated[int | None, typer.Option("--steps", min=1, max=128, help="Checkpoint after this many observations.")]


def _execute(name: str, operation: Coroutine[Any, Any, dict], output: str | None) -> None:
    started = time.monotonic_ns()
    name = "auto " + name
    try:
        result = local_success(name, started, asyncio.run(operation))
    except RuntimeFailure as error:
        result = failure_result(name, started, error)
    except ValidationError:
        result = failure_result(
            name, started, RuntimeFailure(ExitCode.INVALID_INPUT, "INVALID_REQUEST", "Invalid run input.")
        )
    except Exception as error:
        result = failure_result(name, started, internal_failure(error))
    finish_command(result, output or Settings().output)


async def _load_demo(store: SQLiteStore, run_id: str) -> Run:
    run = await store.load(run_id, "local")
    plan = run.plan
    if plan.mode != "demo" or plan.project != "observatory":
        raise rejected("UNSUPPORTED_GOAL", "This command only handles observatory demos.")
    require_demo(Brief(goal=plan.goal, site=plan.source, revision=plan.revision))
    return run


async def _drive(store: SQLiteStore, run: Run, directory: Path | None, steps: int | None) -> dict:
    if run.status in TERMINAL:
        return run.public()
    profile = load_profile(run.profile, directory)
    profile.doctor()
    if digest(profile) != run.provider_hash:
        raise rejected("PROVIDER_CHANGED")
    runner = Runner(store, Observatory(run.plan), profile.model(), digest(profile))
    return (await runner.drive(run, steps=steps)).public()


@auto_app.command()
def doctor(profile: str = "demo", profiles_dir: Profiles = None, output: Output = None) -> None:
    """Check provider metadata without importing plugins or starting a model."""

    async def perform():
        return load_profile(profile, profiles_dir).doctor()

    _execute("doctor", perform(), output)


@auto_app.command()
def run(
    task: Annotated[str, typer.Argument(help="demo or the exact observatory.json example.")] = "demo",
    profile: str = "demo",
    case: str = "pass",
    request_id: str | None = None,
    previous_run: str | None = None,
    ttl: Annotated[int, typer.Option(min=1, max=86400)] = 3600,
    profiles_dir: Profiles = None,
    steps: Steps = None,
    state: StateOption = DEFAULT_DB,
    output: Output = None,
) -> None:
    """Run the offline pass, defect, missing, mixed, or wait example."""

    async def perform():
        if case not in {"pass", "defect", "missing", "mixed", "wait"}:
            raise RuntimeFailure(ExitCode.INVALID_INPUT, "UNKNOWN_CASE", "Choose pass, defect, missing, mixed or wait.")
        plan = make_plan(read_brief(task), case)
        selected = load_profile(profile, profiles_dir)
        selected.doctor()
        store = SQLiteStore(state)
        request = new_run(
            plan=plan,
            owner="local",
            request_id=request_id or uuid4().hex,
            profile=profile,
            provider=selected.providers["model"],
            provider_hash=digest(selected),
            now=utc_now(),
            ttl=ttl,
            previous_run=previous_run,
        )
        saved = await store.create(request)
        if saved.run_id != request.run_id:
            return saved.public()
        return await _drive(store, saved, profiles_dir, steps)

    _execute("run", perform(), output)


@auto_app.command()
def resume(
    run_id: str,
    profiles_dir: Profiles = None,
    steps: Steps = None,
    state: StateOption = DEFAULT_DB,
    output: Output = None,
) -> None:
    """Resume from committed observations using a fresh session."""

    async def perform():
        store = SQLiteStore(state)
        return await _drive(store, await _load_demo(store, run_id), profiles_dir, steps)

    _execute("resume", perform(), output)


@auto_app.command()
def status(run_id: str, state: StateOption = DEFAULT_DB, output: Output = None) -> None:
    """Read the status, remaining work and costs without a model."""

    async def perform():
        return (await _load_demo(SQLiteStore(state), run_id)).public()

    _execute("status", perform(), output)


@auto_app.command("cancel")
def cancel_command(run_id: str, state: StateOption = DEFAULT_DB, output: Output = None) -> None:
    """Stop admitting work and preserve confirmed findings."""

    async def perform():
        store = SQLiteStore(state)
        return (await cancel(store, await _load_demo(store, run_id), utc_now())).public()

    _execute("cancel", perform(), output)


@auto_app.command()
def report(run_id: str, state: StateOption = DEFAULT_DB, output: Output = None) -> None:
    """Read the verified JSON and Markdown views and their manifest."""

    async def perform():
        store = SQLiteStore(state)
        await _load_demo(store, run_id)
        return await store.report(run_id, "local")

    _execute("report", perform(), output)


@auto_app.command("design")
def design_command(task: Annotated[Path, typer.Argument(help="Local feature JSON.")], output: Output = None) -> None:
    """Design a bounded decision table without making model or product calls."""
    from qa_autonomous.feature.design import TableDesigner, design
    from qa_autonomous.sdk.design import Feature

    async def perform():
        try:
            if not task.is_file():
                raise ValueError
            with task.open("rb") as stream:
                raw = stream.read(256 * 1024 + 1)
            if len(raw) > 256 * 1024:
                raise ValueError
            feature = Feature.model_validate_json(raw)
        except (OSError, ValueError):
            raise RuntimeFailure(ExitCode.INVALID_INPUT, "INVALID_REQUEST", "Invalid feature brief.") from None
        plan = await design(feature, TableDesigner())
        return {"design": plan.model_dump(mode="json"), "executed": False, "design_ref": plan.ref}

    _execute("design", perform(), output)
