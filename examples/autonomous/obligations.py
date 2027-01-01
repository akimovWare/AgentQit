"""Offline warehouse example. Scripted search decisions and synthetic read receipts only."""

import argparse
import asyncio
import json
from pathlib import Path

from examples.autonomous.orders_cycle import review
from qa_autonomous.adapters.cycles import SQLiteCycles
from qa_autonomous.adapters.planning import execute, prepare
from qa_autonomous.core.state import after
from qa_autonomous.feature.cycle_state import Check, Profile, Sample, Ticket
from qa_autonomous.feature.obligations import ProjectPolicy
from qa_autonomous.sdk.completion import Completion, Prompt, ProviderPin
from qa_autonomous.sdk.design import Binding, Feature, Objective, Source
from qa_autonomous.sdk.messages import Usage, canonical, digest, utc_now
from qa_runtime.models import OperationDefinition, RegistryDocument
from qa_runtime.registry import OperationRegistry

SETTINGS = Path(__file__).with_name("planning.json")
TASK = "Check expiry. Physical 11, available 8, only reservation 3. Expiration job finished."


def catalog() -> OperationRegistry:
    definitions = [
        ("stock.status", "Reservation status"),
        ("stock.free", "Available units"),
        ("stock.onhand", "Physical units held in warehouse"),
        ("stock.allocated", "Inventory allocated to other orders"),
        ("stock.events", "Inventory events"),
        ("stock.update", "Change physical inventory"),
    ]
    return OperationRegistry(
        RegistryDocument(
            apiVersion="qa.runtime/v1",
            kind="OperationRegistry",
            operations=[
                OperationDefinition(
                    id=name,
                    purpose=purpose,
                    mutating=name == "stock.update",
                    config={
                        "service": "stock",
                        "path": "/" + name,
                        "method": "POST" if name == "stock.update" else "GET",
                    },
                )
                for name, purpose in definitions
            ],
        )
    )


def approved(registry: OperationRegistry) -> Profile:
    checks = tuple(
        Check(
            binding=Binding(
                capability=name, operation="stock." + name, definition_sha256=digest(registry.describe("stock." + name))
            ),
            expected=value,
        )
        for name, value in [("status", "EXPIRED"), ("free", 11), ("onhand", 11)]
    )
    feature = Feature(
        schema="qa.feature/v1",
        key="expiry",
        title="Release a hold",
        revision="v1",
        sources=(
            Source(
                ref="rule",
                kind="requirement",
                revision="v1",
                excerpt="Mark expired holds EXPIRED. Restore availability. Keep physical stock unchanged.",
            ),
            Source(ref="edit", kind="change", revision="v1", excerpt="Expiration now also decrements inventory."),
        ),
        objectives=tuple(
            Objective(name=c.binding.capability, source="rule", capability=c.binding.capability, factors=())
            for c in checks
        ),
    )
    return Profile(
        project="warehouse",
        subject="sample",
        build="v1",
        feature=feature,
        checks=checks,
        catalog=digest(registry.ids()),
    )


class Script:
    pin = ProviderPin(provider="script", version="1", model="offline")

    def answer(self, prompt: Prompt) -> dict:
        if prompt.turn == 1:
            return {
                "changes": ["edit"],
                "facts": [
                    {
                        "source": "rule",
                        "behavior": behavior,
                        "expected": value,
                        "queries": [query],
                        "category": category,
                    }
                    for behavior, value, query, category in [
                        ("Hold state", "EXPIRED", "reservation status", "mandatory"),
                        ("Available units", 11, "available", "mandatory"),
                        ("Physical count", 11, "inventory", "mandatory"),
                        ("Try two simultaneous expirations", 11, "events", "exploratory"),
                    ]
                ],
            }
        choices = {}
        for fact, item in json.loads(prompt.data).items():
            wanted = {"F0": "stock.status", "F1": "stock.free", "F2": "stock.onhand"}.get(fact)
            key = next((k for k, v in item["candidates"].items() if v["operation"] == wanted), "NONE")
            choices[fact] = {"key": key, "refinement": "physical" if key == "NONE" else None}
        return {"choices": choices}

    async def complete(self, prompt: Prompt) -> Completion:
        return Completion(
            prompt=digest(prompt),
            answer=canonical(self.answer(prompt)).decode(),
            usage=Usage(input_tokens=0, output_tokens=0, meter_complete=True),
        )

    async def aclose(self) -> None:
        pass


async def read(ticket: Ticket) -> Sample:
    value = {"stock.status": "EXPIRED", "stock.free": 11, "stock.onhand": 8}[ticket.binding.operation]
    now = utc_now()
    return Sample(ticket=ticket, value=value, observed_at=now, valid_until=after(now, 300))


async def run(settings: Path, state: Path, request_id: str) -> dict:
    policy = ProjectPolicy.load(settings)
    registry = catalog()
    profile = approved(registry)
    script = Script()
    try:
        record = await prepare(TASK, profile.feature, policy, registry, script)
    finally:
        await script.aclose()
    coverage, cycle = await execute(
        record,
        task=TASK,
        policy=policy,
        registry=registry,
        profile=profile,
        request_id=request_id,
        store=SQLiteCycles(state),
        reader=read,
        auditor=review,
    )
    return {
        "coverage": coverage.model_dump(mode="json"),
        "selections": record.plan.model_dump(mode="json")["selections"],
        "report": cycle.snapshot() if cycle else None,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--request-id", required=True)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.settings, args.state, args.request_id)), indent=2))
