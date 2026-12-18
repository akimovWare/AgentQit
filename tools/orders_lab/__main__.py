import asyncio
import json

from .runner import evaluate

report = asyncio.run(evaluate())
print(json.dumps(report))
raise SystemExit(0 if report["clean"] == "verified_PASS" and report["defective"] == "verified_FAIL" else 1)
