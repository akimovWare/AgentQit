"""Exercise the real offline benchmark and its machine-readable contract."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import platform
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools/benchmark_runtime.py"
spec = importlib.util.spec_from_file_location("benchmark_runtime", SCRIPT)
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


def test_offline_runtime_and_journal_report(tmp_path):
    output = tmp_path / "bench" / "report.json"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--output",
            str(output),
            "--revision",
            "fixture-tree",
            "--warmups",
            "0",
            "--samples",
            "1",
        ],
        check=True,
        cwd=tmp_path,
    )
    raw = output.read_text()
    assert "fixture-user" not in raw and "fixture-value" not in raw
    report = json.loads(raw)
    schema = json.loads((ROOT / "docs/schemas/runtime-benchmark-v3.json").read_text())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(report)

    assert report["revision"] == "fixture-tree"
    assert report["python"] == platform.python_version()
    assert report["warmups"] == 0 and report["samples"] == 1
    assert report["http_mode"] == "mock"
    cases = {(row["transport"], row["mode"]): row["counts"] for row in report["runtime"]}
    for transport in ("http", "db"):
        for mode in ("single", "shared", "independent"):
            counts = cases[transport, mode]
            reads = 1 if mode == "single" else 100
            assert counts["sessions"] == (100 if mode == "independent" else 1)
            assert counts["operations"] == counts["handler_calls"] == reads
            owners = 1 if mode == "shared" else reads
            assert counts["builds"] == counts["compilations"] == counts["runtime_closes"] == owners
            for event in ("creations", "acquisitions", "closes"):
                expected = reads if event == "acquisitions" else owners
                assert counts[f"client_{event}"] == (expected if transport == "http" else 0)
                assert counts[f"pool_{event}"] == (expected if transport == "db" else 0)

    assert [(row["record_bytes"], row["backend"]) for row in report["evidence"]] == [
        (size, backend) for size in (8192, 65536) for backend in ("file", "sqlite")
    ]
    for row in report["evidence"]:
        storage = row["storage_bytes"]
        assert storage > 200 * row["record_bytes"]  # Includes the manifest.
        assert row["storage_min_bytes"] == storage == row["storage_max_bytes"]
        if row["backend"] == "sqlite":
            summary = row["summary"]
            assert summary == row["initial_summary"] and summary["bytes_decoded"] < 1024
            assert summary == {
                "pages": 1,
                "records": 1,
                "connections": 1,
                "selects": 3,
                "payloads_read": 0,
                "bytes_decoded": summary["bytes_decoded"],
            }
            assert row["detail"]["connections"] == row["detail"]["payloads_read"] == 1
            assert row["detail"]["selects"] == 4
            assert row["detail"]["bytes_decoded"] == 390 + row["record_bytes"]
            traversal = row["traversal"]
            assert traversal == {
                "pages": 10,
                "records": 200,
                "connections": 10,
                "selects": 30,
                "payloads_read": 0,
                "bytes_decoded": 3900 + 200 * (summary["bytes_decoded"] - 390),
            }
            continue
        manifest = storage - 200 * row["record_bytes"]
        one = {"pages": 1, "records": 1, "metadata_checks": 200}
        assert row["initial_summary"] == {**one, "files_read": 201, "bytes_decoded": storage}
        assert row["summary"] == {**one, "files_read": 1, "bytes_decoded": manifest}
        assert row["detail"] == {**one, "files_read": 2, "bytes_decoded": manifest + row["record_bytes"]}
        assert row["traversal"] == {
            "pages": 10,
            "records": 200,
            "metadata_checks": 2000,
            "files_read": 10,
            "bytes_decoded": 10 * manifest,
        }
    for row in report["runtime"] + report["evidence"]:
        for timing in row["timing_ms"].values():
            assert timing["p50"] == timing["p95"]  # One sample. No wall-clock gate.


def test_nearest_rank_percentiles_are_computed_in_milliseconds():
    assert benchmark.percentiles([i * 1_000_000 for i in range(20, 0, -1)]) == {"p50": 10, "p95": 19}


def test_warmup_samples_are_discarded(monkeypatch):
    calls = Counter()

    async def sample(*args):
        elapsed = [100, 2, 4][calls[args]]
        calls[args] += 1
        return {}, {"batch": elapsed * 1_000_000}

    monkeypatch.setattr(benchmark, "runtime_sample", sample)
    monkeypatch.setattr(benchmark, "journal_sample", sample)
    report = asyncio.run(benchmark.benchmark("fixture-tree", 1, 2, benchmark.MOCK_ORIGIN))
    assert len(calls) == 10 and set(calls.values()) == {3}
    for row in report["runtime"] + report["evidence"]:
        assert row["timing_ms"]["batch"] == {"p50": 2, "p95": 4}


def test_optional_loopback_workload():
    with benchmark.http_origin(True) as origin:
        assert origin.startswith("http://127.0.0.1:")
        row, _ = asyncio.run(benchmark.runtime_sample("http", "single", origin))
    assert row["counts"]["client_acquisitions"] == row["counts"]["client_closes"] == 1


@pytest.mark.parametrize("option,value", [("--warmups", "-1"), ("--samples", "0")])
def test_invalid_sample_sizes_fail_before_running(tmp_path, monkeypatch, option, value):
    output = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--output", str(output), option, value])
    with pytest.raises(SystemExit) as error:
        benchmark.main()
    assert error.value.code == 2
    assert not output.exists()
