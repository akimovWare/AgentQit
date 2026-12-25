"""Offline release checks. No target access, credentials or provider code."""

import io
import json
import stat
from zipfile import ZipFile, ZipInfo

import pytest
from pydantic import ValidationError

from qa_autonomous.feature.releases import Compatibility, Package, Pin, Release, Target, package, sha256, verify
from qa_autonomous.sdk.messages import canonical
from qa_runtime.errors import RuntimeFailure

TARGET = Target(product="museum", profile="day-pass", environment="qa")
RUNTIME = Compatibility(agentqit="1.0.0", plugin="2.0.0")


def build(version="1.0.0", *, extra=None):
    operation = {
        "id": "visits.preview",
        "purpose": "Check admission",
        "kind": "http",
        "mutating": False,
        "config": {"service": "visits", "method": "GET", "path": "/preview"},
    }
    registry = {"apiVersion": "qa.runtime/v1", "kind": "OperationRegistry", "operations": [operation]}
    files = {
        "steps/visits.yaml": ("operations", canonical(registry)),
        "contracts/visits.json": ("contract", b'{"method":"GET"}'),
        "guides/help.md": ("guide", f"Describe admission at {version}".encode()),
        **(extra or {}),
    }
    return package(
        target=TARGET,
        version=version,
        revision="a" * 40,
        compatible=(RUNTIME,),
        files=files,
        contracts={"visits.preview": "contracts/visits.json"},
    )


def pin(bundle, generation=1):
    return Pin(
        **TARGET.model_dump(),
        generation=generation,
        manifest_sha256=sha256(bundle.manifest),
        archive_sha256=sha256(bundle.archive),
        approval="operator",
    )


def test_reproducible_archive_isolated_runs_and_no_latest_fallback():
    a, b = build(), build("1.0.1")
    assert a == build()
    approved = Release.model_validate_json(a.manifest).operations
    snap = verify(a, pin=pin(a), target=TARGET, runtime=RUNTIME, approved=approved)
    next_snap = verify(b, pin=pin(b, 2), target=TARGET, runtime=RUNTIME, approved=approved)
    assert snap.files != next_snap.files
    first = snap.registry().get("visits.preview")
    assert first.config["method"] == "GET"
    first.config["method"] = "POST"
    with pytest.raises(RuntimeFailure):
        snap.verify_operation(first)
    assert snap.registry().get("visits.preview").config["method"] == "GET"
    with pytest.raises(RuntimeFailure):
        verify(b, pin=snap.pin, target=TARGET, runtime=RUNTIME, approved=approved)
    with pytest.raises(RuntimeFailure):
        verify(
            a,
            pin=snap.pin,
            target=TARGET.model_copy(update={"product": "different"}),
            runtime=RUNTIME,
            approved=approved,
        )
    with pytest.raises(RuntimeFailure):
        verify(
            a, pin=snap.pin, target=TARGET, runtime=RUNTIME.model_copy(update={"plugin": "3.0.0"}), approved=approved
        )
    with pytest.raises(RuntimeFailure):
        verify(a, pin=snap.pin, target=TARGET, runtime=RUNTIME, approved=())


@pytest.mark.parametrize(
    "name", ["../untrusted.md", "/outside.md", "steps/a.py", "a\\b.md", "guide.X", "x/./a.md", "GUIDES/help.md"]
)
def test_untrusted_or_colliding_path(name):
    with pytest.raises((RuntimeFailure, ValidationError)):
        build(extra={name: ("guide", b"data")})


@pytest.mark.parametrize("mode", ["fake-method", "bad-hash", "link", "hidden", "truncated", "damaged", "omitted"])
def test_wrong_or_incomplete_artifact_rejected_even_with_recomputed_file_hashes(mode):
    base = build()
    manifest = json.loads(base.manifest)
    approved = Release.model_validate_json(base.manifest).operations
    buf = io.BytesIO()
    with ZipFile(io.BytesIO(base.archive)) as src, ZipFile(buf, "w") as out:
        for i, info in enumerate(src.infolist()):
            data = src.read(info)
            if info.filename.endswith(".yaml"):
                if mode == "omitted":
                    continue
                if mode == "fake-method":
                    data = data.replace(b"GET", b"POST")
                    manifest["files"][i]["sha256"] = sha256(data)
                if mode == "bad-hash":
                    data += b" "
                if mode == "link":
                    info.external_attr = (stat.S_IFLNK | 0o700) << 16
            out.writestr(info, data)
        if mode == "hidden":
            out.writestr(ZipInfo("extra.py"), b"extra")
    raw = buf.getvalue()
    if mode == "truncated":
        raw = raw[:12]
    manifest["archive_sha256"] = sha256(raw)
    candidate = Package(canonical(manifest), raw)
    if mode == "damaged":
        candidate = Package(candidate.manifest, raw + b"changed")
    with pytest.raises(RuntimeFailure):
        verify(candidate, pin=pin(candidate), target=TARGET, runtime=RUNTIME, approved=approved)


@pytest.mark.parametrize("data", [b"{a: 1, a: 2}", b"foo: &dup 1\nbar: *dup", b"!!binary abc"])
def test_ambiguous_documents_denied(data):
    with pytest.raises(RuntimeFailure):
        build(extra={"contracts/other.yaml": ("contract", data)})


@pytest.mark.parametrize("ref", ["$ref", "$dynamicRef", "$recursiveRef"])
def test_resolve_contracts_before_packaging(ref):
    with pytest.raises(RuntimeFailure):
        build(extra={"contracts/visits.json": ("contract", canonical({"fields": [{ref: "other.json"}]}))})


@pytest.mark.parametrize(
    "override",
    [
        {"method": "POST"},
        {"path": "//another.invalid"},
        {"path": "/v1/../other"},
        {"path": "/file%2fother"},
        {"path": "https://another.invalid"},
        {"service": "host.invalid:81"},
        {"headers": {"X-Other": "set"}},
    ],
)
def test_release_cannot_redirect_a_read_or_add_a_write(override):
    with ZipFile(io.BytesIO(build().archive)) as archive:
        doc = json.loads(archive.read("steps/visits.yaml"))
    doc["operations"][0]["config"].update(override)
    with pytest.raises(RuntimeFailure):
        build(extra={"steps/visits.yaml": ("operations", canonical(doc))})


def test_release_rejects_embedded_codecs():
    with ZipFile(io.BytesIO(build().archive)) as archive:
        doc = json.loads(archive.read("steps/visits.yaml"))
    doc["codecs"] = {"custom": {"format": "json"}}
    with pytest.raises(RuntimeFailure):
        build(extra={"steps/visits.yaml": ("operations", canonical(doc))})
