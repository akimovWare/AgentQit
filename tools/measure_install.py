"""Measure one installed wheel in isolated Python from outside the checkout."""

from __future__ import annotations

import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from importlib.metadata import distributions
from pathlib import Path


def measure() -> dict:
    prefix = Path(sys.prefix).resolve()
    installed = list(distributions())
    files = {
        Path(dist.locate_file(item)).resolve()
        for dist in installed
        for item in dist.files or ()
        if item.suffix != ".pyc"
    }
    assert files and all(path.is_relative_to(prefix) for path in files)
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
    qa = str(Path(sys.executable).with_name("qa"))
    mcp = str(Path(sys.executable).with_name("agentqit-mcp"))
    with tempfile.TemporaryDirectory() as directory:
        workspace = str(Path(directory) / "workspace")
        subprocess.run([qa, "workspace", "init", "--directory", workspace], env=env, capture_output=True, check=True)
        commands = {
            "qa_version": [qa, "--version"],
            "http_plan": [qa, "workspace", "plan", "items.list", "--workspace", workspace],
            "mcp_version": [mcp, "--version"],
        }
        samples = {name: [] for name in commands}
        for index in range(6):
            for name, args in commands.items():
                started = time.perf_counter_ns()
                result = subprocess.run(args, env=env, capture_output=True, check=True, timeout=120)
                elapsed = (time.perf_counter_ns() - started) / 1_000_000
                if name == "http_plan":
                    assert json.loads(result.stdout)["result"]["network_checked"] is False
                if index:
                    samples[name].append(round(elapsed, 3))
    return {
        "platform": platform.system(),
        "python": platform.python_version(),
        "distributions": len(installed),
        "packages": sorted(dist.name for dist in installed),
        "bytes": sum(path.stat().st_size for path in files if path.is_file()),
        "samples_ms": samples,
        "median_ms": {key: statistics.median(values) for key, values in samples.items()},
    }


if __name__ == "__main__":
    print(json.dumps(measure(), indent=2))
