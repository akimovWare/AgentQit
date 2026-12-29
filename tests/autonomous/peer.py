"""An isolated decision peer using only the standard library."""

import json
import sys

for line in sys.stdin:
    step = json.loads(line)
    response = {
        key: step[key]
        for key in ("provider", "run_id", "attempt_id", "call_id", "plan_ref", "plan_version", "deadline_at")
    }
    response["schema"] = "qa.reply/v1"
    response["decision"] = {
        "schema": "qa.decision/v1",
        "plan_version": step["plan_version"],
        "proposal": {
            "kind": "propose_action",
            "operation": step["operations"][0],
            "check_id": step["checks"][0],
            "input_refs": step["input_refs"],
            "expected_ref": step["facts"][0]["ref"],
        },
    }
    response["usage"] = {"input_tokens": 0, "output_tokens": 0, "meter_complete": True}
    if "wrong" in sys.argv:
        response["attempt_id"] = "late"
    if "extra" in sys.argv:
        response["decision"]["proposal"]["permission"] = True
    print(json.dumps(response), flush=True)
