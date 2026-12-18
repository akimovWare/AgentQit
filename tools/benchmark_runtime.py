"""Measure offline workspace reads, resource lifetimes and durable journal paging."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import sqlite3
import subprocess
import threading
from collections import Counter
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from inspect import iscoroutinefunction
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch

import asyncpg
import httpx

from qa_runtime import application, evidence
from qa_runtime.adapters import sqlite_evidence
from qa_runtime.application import WorkspaceApplication
from qa_runtime.compiler import CatalogCompiler
from qa_runtime.contracts import CommandResult
from qa_runtime.engine import QaRuntime
from qa_runtime.evidence import EvidenceRecord, RunStore, journal_io
from qa_runtime.handlers.database import DatabaseOperationHandler
from qa_runtime.handlers.http import HttpOperationHandler
from qa_runtime.workspace import Workspace

READS = 100
RECORDS = 200
RECORD_BYTES = (8192, 65536)
PAGE_SIZE = 20
QUERY = "SELECT $1::integer"
ITEM = {"id": 17}
MOCK_ORIGIN = "https://api.example.invalid"


@contextmanager
def http_origin(loopback):
    if not loopback:
        yield MOCK_ORIGIN
        return

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def do_GET(self):
            if self.path != "/items/17":
                self.send_error(404)
                return
            data = json.dumps(ITEM).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


@asynccontextmanager
async def workspace(origin=MOCK_ORIGIN, *, backend="file"):
    """A fresh application, config and private journal root for each sample."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        files = {
            "agentqit.yaml": {"apiVersion": "agentqit/v1", "name": "benchmark", "registry": ["operations.yaml"]},
            "profile.yaml": {
                "environment": "qa",
                "services": {"api": {"baseUrl": origin}},
                "databases": {
                    "db": {
                        "dsn": "postgresql://db.example.invalid/benchmark",
                        "usernameRef": "bench/user",
                        "passwordRef": "bench/pass",
                    }
                },
                "credentials": {
                    "provider": "env",
                    "bindings": {"bench/user": "BENCH_USER", "bench/pass": "BENCH_PASS"},
                },
            },
            "operations.yaml": {
                "apiVersion": "qa.runtime/v1",
                "kind": "OperationRegistry",
                "operations": [
                    {
                        "id": "http.read",
                        "kind": "http",
                        "purpose": "Read a synthetic item",
                        "parameters": {"id": {"type": "integer", "required": True, "location": "path"}},
                        "config": {"service": "api", "method": "GET", "path": "/items/{id}"},
                    },
                    {
                        "id": "db.read",
                        "kind": "db-query",
                        "purpose": "Read a synthetic value",
                        "parameters": {"id": {"type": "integer", "required": True}},
                        "config": {"database": "db", "statement": QUERY, "bindings": ["id"], "fetch": "value"},
                    },
                ],
            },
        }
        if backend != "file":
            files["agentqit.yaml"]["sessions"] = {"evidenceBackend": backend}
        for name, config in files.items():
            (root / name).write_text(json.dumps(config), encoding="utf-8")
        env = {"BENCH_USER": "fixture-user", "BENCH_PASS": "fixture-value"}
        app = WorkspaceApplication(Workspace.load(root, env=env), env=env)
        try:
            yield app
        finally:
            await app.aclose()


@contextmanager
def timed(durations: Counter, stage: str):
    start = perf_counter_ns()
    try:
        yield
    finally:
        durations[stage] += perf_counter_ns() - start


def instrument(target, method, event, stage, counts, durations):
    original = getattr(target, method)

    async def call_async(*args, **kwargs):
        counts[event] += 1
        with timed(durations, stage):
            return await original(*args, **kwargs)

    def call(*args, **kwargs):
        counts[event] += 1
        with timed(durations, stage):
            return original(*args, **kwargs)

    return patch.object(target, method, call_async if iscoroutinefunction(original) else call)


@contextmanager
def probes(counts, durations, origin):
    """Keep the real handlers, adapter caches, ownership and close paths."""

    def respond(request):
        assert request.method == "GET" and request.url.path == "/items/17"
        return httpx.Response(200, json=ITEM)

    class Client(httpx.AsyncClient):
        def __init__(self, **kwargs):
            transport = httpx.MockTransport(respond) if origin == MOCK_ORIGIN else None
            super().__init__(transport=transport, trust_env=False, **kwargs)
            counts["client_creations"] += 1

        def stream(self, method, url, **kwargs):
            assert method == "GET" and url == f"{origin}/items/17"
            counts["client_acquisitions"] += 1
            return super().stream(method, url, **kwargs)

        async def aclose(self):
            assert not self.is_closed
            await super().aclose()
            counts["client_closes"] += 1

    class Pool:
        closed = False

        def acquire(self, *, timeout):
            assert not self.closed
            counts["pool_acquisitions"] += 1
            return nullcontext(self)

        def transaction(self, *, readonly):
            assert readonly
            return nullcontext()

        async def fetchval(self, statement, value, *, timeout):
            assert statement == QUERY and value == ITEM["id"]
            return value

        async def close(self):
            assert not self.closed
            self.closed = True
            counts["pool_closes"] += 1

        def terminate(self):
            raise AssertionError("Pool close failed")

    async def create_pool(**kwargs):
        counts["pool_creations"] += 1
        return Pool()

    with ExitStack() as stack:
        stack.enter_context(patch.object(httpx, "AsyncClient", Client))
        stack.enter_context(patch.object(asyncpg, "create_pool", create_pool))
        for target, method, event, stage in (
            (application, "build_runtime", "builds", "setup"),
            (CatalogCompiler, "compile", "compilations", "compile"),
            (QaRuntime, "aclose", "runtime_closes", "cleanup"),
            (HttpOperationHandler, "execute", "handler_calls", "handler"),
            (DatabaseOperationHandler, "execute", "handler_calls", "handler"),
        ):
            stack.enter_context(instrument(target, method, event, stage, counts, durations))
        yield


def success(outcome):
    assert outcome.status == "success" and not outcome.warnings, outcome.error or outcome.warnings
    return outcome.result


async def runtime_sample(transport, mode, origin):
    counts = Counter(
        client_creations=0,
        client_acquisitions=0,
        client_closes=0,
        pool_creations=0,
        pool_acquisitions=0,
        pool_closes=0,
    )
    durations = Counter()
    sessions = READS if mode == "independent" else 1
    per_session = READS if mode == "shared" else 1
    with probes(counts, durations, origin):
        async with workspace(origin) as app:
            with timed(durations, "batch"):
                for _ in range(sessions):
                    session_id = success(await app.open_session())["session_id"]
                    counts["sessions"] += 1
                    for _ in range(per_session):
                        with timed(durations, "end_to_end"):
                            outcome = await app.invoke(f"{transport}.read", dict(ITEM), session_id=session_id)
                        payload = success(outcome)
                        assert outcome.evidence
                        if transport == "http":
                            assert payload["status_code"] == 200 and payload["body"] == ITEM
                        else:
                            assert payload["value"] == ITEM["id"]
                        counts["operations"] += 1
                    success(await app.close_session(session_id))

    resource = "client" if transport == "http" else "pool"
    assert counts["operations"] == counts["handler_calls"] == counts[f"{resource}_acquisitions"]
    assert sessions <= counts["builds"] == counts["runtime_closes"] <= counts["operations"]
    assert 0 < counts["compilations"] <= counts["builds"]
    assert sessions <= counts[f"{resource}_creations"] == counts[f"{resource}_closes"] <= counts["operations"]
    return {"transport": transport, "mode": mode, "counts": dict(counts)}, durations


def journal_fixture(size: int):
    """Pad the body once so each complete encoded record is exactly size bytes."""
    started = datetime(2026, 1, 1, microsecond=1, tzinfo=UTC)
    result = CommandResult.success(
        command="invoke http.read",
        run_id="run_0000",
        environment="qa",
        started_at=started,
        finished_at=started + timedelta(milliseconds=1),
        duration_ms=1,
        result={"body": ""},
    )
    record = EvidenceRecord(
        operation_id="http.read", started_at=started, input=ITEM, requested_input=ITEM, result=result
    )
    result.result["body"] = "x" * (size - len(evidence._encode(record.payload())))
    return result


@contextmanager
def read_probes(backend, counts):
    """Count application reads and JSON inputs, independently of OS cache behavior."""

    def decode(encoded):
        counts["bytes_decoded"] += len(encoded)
        return json.loads(encoded)

    codec = SimpleNamespace(loads=decode, dumps=json.dumps)
    if backend == "sqlite":
        connect = sqlite3.connect
        counts["payloads_read"] = 0

        def observe(statement):
            if statement.startswith("SELECT "):
                counts["selects"] += 1
                if "finished, payload FROM attempts" in statement:
                    counts["payloads_read"] += 1

        def open_connection(*args, **kwargs):
            db = connect(*args, **kwargs)
            counts["connections"] += 1
            db.set_trace_callback(observe)
            return db

        with patch.object(sqlite3, "connect", open_connection), patch.object(sqlite_evidence, "json", codec):
            yield
        return

    read = RunStore._read_descriptor

    def read_file(descriptor):
        counts["files_read"] += 1
        return read(descriptor)

    class FileProbes:
        def __getattr__(self, name):
            return getattr(os, name)

        def stat(self, *args, **kwargs):
            counts["metadata_checks"] += 1
            return os.stat(*args, **kwargs)

    with (
        patch.object(RunStore, "_read_descriptor", staticmethod(read_file)),
        patch.object(evidence, "os", FileProbes()),
        patch.object(evidence, "json", codec),
    ):
        yield


async def read_pages(app, session_id, limit, expected, durations, stage):
    counts = Counter()
    attempts = []
    detail = stage == "detail"
    with read_probes(app.sessions.settings.evidence_backend, counts), timed(durations, stage):
        for offset in range(0, len(expected), limit):
            page = await journal_io(app.sessions.evidence, session_id, limit=limit, offset=offset, detail=detail)
            assert page["total"] == RECORDS and page["offset"] == offset
            counts["pages"] += 1
            attempts.extend(page["attempts"])
    assert [item["attempt_id"] for item in attempts] == expected
    assert all(item["result"]["status"] == "success" and ("result" in item["result"]) is detail for item in attempts)
    counts["records"] = len(attempts)
    return dict(counts)


async def journal_sample(size, backend="file"):
    durations = Counter()
    result = journal_fixture(size)
    async with workspace(backend=backend) as app:
        # Keep the manifest's serialized timestamp length identical even on whole seconds.
        with patch.object(evidence, "datetime", SimpleNamespace(now=lambda tz: result.started_at)):
            session = success(await app.open_session())
        session_id = session["session_id"]
        journal = app.sessions._lookup(session_id).journal
        ids = []
        with timed(durations, "write"):
            for index in range(RECORDS):
                started = result.started_at + timedelta(microseconds=index)
                attempt = await journal_io(journal.begin, "http.read", ITEM, requested_input=ITEM, started_at=started)
                await journal_io(
                    journal.finish,
                    attempt,
                    result.model_copy(
                        update={
                            "run_id": f"run_{index:04d}",
                            "started_at": started,
                            "finished_at": started + timedelta(milliseconds=1),
                        }
                    ),
                )
                ids.append(attempt.attempt_id)
        files = {path.name: path.stat().st_size for path in Path(session["journal"]).iterdir()}
        if backend == "file":
            assert all(files[f"{attempt_id}.json"] == size for attempt_id in ids)
        initial = await read_pages(app, session_id, 1, ids[:1], durations, "initial_summary")
        summary = await read_pages(app, session_id, 1, ids[:1], durations, "summary")
        detail = await read_pages(app, session_id, 1, ids[:1], durations, "detail")
        traversal = await read_pages(app, session_id, PAGE_SIZE, ids, durations, "traversal")
        success(await app.close_session(session_id))
        if backend == "sqlite":
            with closing(sqlite3.connect(journal.path.as_uri() + "?mode=ro", uri=True)) as db:
                saved = db.execute("SELECT attempt_id, length(payload) FROM attempts WHERE finished=1")
                assert dict(saved) == dict.fromkeys(ids, size)
    return {
        "backend": backend,
        "record_bytes": size,
        "storage_bytes": sum(files.values()),
        "initial_summary": initial,
        "summary": summary,
        "detail": detail,
        "traversal": traversal,
    }, durations


def percentiles(values):
    ordered = sorted(values)
    return {f"p{p}": round(ordered[math.ceil(p * len(ordered) / 100) - 1] / 1_000_000, 6) for p in (50, 95)}


async def benchmark(revision, warmups, samples, origin):
    async def measure(workload, *args):
        for _ in range(warmups):
            await workload(*args)
        rows = [await workload(*args) for _ in range(samples)]
        # Random attempt IDs can change SQLite B-tree page occupancy. Keep
        # measured file sizes separate from deterministic application counters.
        storage = sorted(row.pop("storage_bytes") for row, _ in rows if "storage_bytes" in row)
        counts, stages = rows[0]
        assert all(row == counts and totals.keys() == stages.keys() for row, totals in rows)
        if storage:
            counts.update(
                storage_bytes=storage[(len(storage) - 1) // 2],
                storage_min_bytes=storage[0],
                storage_max_bytes=storage[-1],
            )
        return {**counts, "timing_ms": {stage: percentiles([times[stage] for _, times in rows]) for stage in stages}}

    return {
        "schema_version": "qa.runtime-benchmark/v3",
        "revision": revision,
        "python": platform.python_version(),
        "system": platform.system(),
        "http_mode": "mock" if origin == MOCK_ORIGIN else "loopback",
        "warmups": warmups,
        "samples": samples,
        "fixtures": {"reads": READS, "records": RECORDS, "record_bytes": RECORD_BYTES, "page_size": PAGE_SIZE},
        "runtime": [
            await measure(runtime_sample, transport, mode, origin)
            for transport in ("http", "db")
            for mode in ("single", "shared", "independent")
        ],
        "evidence": [
            await measure(journal_sample, size, backend) for size in RECORD_BYTES for backend in ("file", "sqlite")
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--revision", help="Source revision (defaults to the checked out HEAD tree ID)")
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--loopback", action="store_true", help="Replace mock HTTP with a local HTTP/1.1 fixture")
    args = parser.parse_args()
    if args.warmups < 0 or args.samples < 1:
        parser.error("Use nonnegative warmups and at least one sample")
    revision = (
        args.revision
        or subprocess.check_output(
            ["git", "rev-parse", "HEAD^{tree}"], cwd=Path(__file__).resolve().parents[1], text=True
        ).strip()
    )
    with http_origin(args.loopback) as origin:
        report = asyncio.run(benchmark(revision, args.warmups, args.samples, origin))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")


if __name__ == "__main__":
    main()
