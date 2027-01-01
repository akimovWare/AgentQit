"""Render and validate a complete immutable report bundle."""

from __future__ import annotations

import hashlib
import json
import re

from qa_autonomous.feature.audit import Report
from qa_autonomous.sdk.messages import canonical, digest, rejected

FORMATS = ("application/json", "text/markdown")


def _safe(value: object) -> str:
    return re.sub(r"([\\`*_{}\[\]()<>#+!|])", r"\\\1", " ".join(str(value).splitlines()))


def _cycle_markdown(snapshot: dict) -> str:
    report = Report.model_validate_json(canonical(snapshot["audit"]))
    if report.verdict != snapshot["verdict"] or report.run != snapshot["run_id"]:
        raise rejected("INCONSISTENT_REPORT")
    lines = [
        f"# QA cycle {_safe(report.run)}",
        "",
        f"**{snapshot['status']} / {report.verdict}**",
        "",
        f"{_safe(snapshot['project'])} / {_safe(snapshot['goal'])} · {_safe(snapshot['reason'])}",
        "",
        f"Request {_safe(snapshot['request_id'])} · {snapshot['created_at']} to {snapshot['finished_at']}",
        "",
        "## Approved observations",
        "",
    ]
    for check in snapshot["profile"]["checks"]:
        binding = check["binding"]
        expected = check["expected"]
        if isinstance(expected, list):
            expected = ", ".join(f"{v['vector']}={v['value']}" for v in expected)
        lines.append(f"    {binding['capability']} / {binding['operation']} expected={expected}")
    lines += [
        "",
        "## Coverage",
        "",
        *("    " + line for line in report.text().splitlines()),
        "",
        "## Actions and cost",
        "",
        "    " + json.dumps(snapshot["usage"], sort_keys=True),
    ]
    if planning := snapshot.get("planning"):
        pin = planning["pin"]
        lines.append(f"    {pin['provider']} / {_safe(pin['model'])} / {_safe(pin['version'])}")
        for call in planning["calls"]:
            lines.append(f"    {call['call_id']} {call['outcome']}")
            if decision := call["decision"]:
                lines.append(f"    {decision['mode']} {decision['choice'] or '-'} / {_safe(decision['reason'])}")
    operations = {r.target.check: r.target.operation for r in report.checks}
    for action in snapshot["actions"]:
        lines.append(
            f"    {action['position']} {action['action']} {action['step']['stage']} "
            f"{action['check'] or '-'} {operations.get(action['check'], '-')} {action['outcome']}"
        )
    lines += ["", "## Journal", ""]
    for entry in snapshot["journal"]:
        lines.append(
            f"    {entry['ref']} {entry['operation']} {entry['attempt']} {entry['action']} {entry['observed_at']}"
        )
        if entry.get("source_attempt"):
            lines.append(f"    Session {entry['source_session']} / {entry['source_attempt']}")
    return "\n".join([*lines, "", f"Snapshot {digest(snapshot)}", ""])


def markdown(snapshot: dict) -> str:
    if snapshot.get("schema") == "qa.cycle-report/v1":
        return _cycle_markdown(snapshot)
    heading = "QA demo report" if snapshot.get("mode") == "demo" else "QA report"
    lines = [
        f"# {heading} {_safe(snapshot['run_id'])}",
        "",
        f"**{snapshot['status']} / {snapshot['verdict']}**",
        "",
        _safe(snapshot["goal"]),
        "",
        f"Build {_safe(snapshot['build'])} · {_safe(snapshot['environment'])} · {_safe(snapshot['revision'])}",
        "",
        f"From {_safe(snapshot['created_at'])} to {_safe(snapshot['finished_at'])}",
        "",
    ]
    for c in snapshot["checks"]:
        lines += [
            f"## {_safe(c['criterion'])} / {_safe(c['check_id'])} — {c['verdict']}",
            "",
            _safe(c["expectation"]),
            "",
            f"Object {_safe(c['subject'])}, operation {_safe(c['operation'])}",
            "",
            f"Expected {_safe(c.get('expected', 'unavailable'))}",
            "",
            f"Observed {_safe(c.get('actual', 'unavailable'))}",
            "",
            _safe(c.get("reason") or c.get("gap") or ""),
            "",
            "Evidence " + ", ".join(_safe(v) for v in c["refs"]),
            "",
        ]
    for finding in snapshot["findings"]:
        lines.extend(
            [
                f"## Finding {_safe(finding['finding_id'])}",
                "",
                _safe(finding["hypothesis"]),
                "",
                finding["alternative"],
                "",
                finding["next"],
                "",
            ]
        )
    lines += [
        "## Coverage and cost",
        "",
        _safe(snapshot.get("reason") or "No stop condition"),
        "",
        _safe(json.dumps(snapshot["usage"], sort_keys=True)),
        "",
        _safe(snapshot["next"]),
        "",
        f"Snapshot {digest(snapshot)}",
        "",
    ]
    return "\n".join(lines)


def bundle(snapshot: dict) -> dict[str, bytes]:
    return {FORMATS[0]: canonical(snapshot), FORMATS[1]: markdown(snapshot).encode()}


def manifest(snapshot: dict, objects: dict[str, bytes]) -> dict:
    if not set(FORMATS) <= objects.keys() or any(not value for value in objects.values()):
        raise rejected("INCOMPLETE_REPORT")
    if bundle(snapshot).items() - objects.items():
        raise rejected("INCONSISTENT_REPORT")
    return {
        "schema": "qa.manifest/v1",
        "run_id": snapshot["run_id"],
        "snapshot": digest(snapshot),
        "objects": {
            name: {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()} for name, raw in objects.items()
        },
    }
