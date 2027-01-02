"""Opt-in planning for a host-scoped registry and a prepared direct-observation cycle."""

from contextlib import ExitStack

from qa_autonomous.adapters.discovery import catalog_search
from qa_autonomous.core.discovery import Candidate
from qa_autonomous.feature.cycle import Journal, Reader, drive
from qa_autonomous.feature.cycle_state import Cycle, Profile
from qa_autonomous.feature.obligations import Coverage, Plan, ProjectPolicy, assess
from qa_autonomous.feature.planning import Counter, propose
from qa_autonomous.feature.workflow import Auditor
from qa_autonomous.sdk.completion import Provider, Recording, Replay
from qa_autonomous.sdk.design import Feature
from qa_autonomous.sdk.messages import Message, UniqueJSON, digest, rejected
from qa_runtime.registry import OperationRegistry
from qa_runtime.security import SecretRedactor


class ProposalRecord(UniqueJSON, Message):
    plan: Plan
    recording: Recording


async def prepare(
    task: str,
    feature: Feature,
    policy: ProjectPolicy,
    registry: OperationRegistry,
    provider: Provider,
    *,
    redactor: SecretRedactor | None = None,
    count_tokens: Counter | None = None,
) -> ProposalRecord:
    def catalog():
        return tuple(Candidate(operation=op.id, purpose=op.purpose) for op in registry.operations() if not op.mutating)

    with ExitStack() as resources:
        plan, recording = await propose(
            task,
            feature,
            policy,
            provider,
            catalog=catalog,
            open_search=lambda: resources.enter_context(catalog_search(registry, policy.search)),
            count_tokens=count_tokens,
            redactor=redactor,
        )
    return ProposalRecord(plan=plan, recording=recording)


async def execute(
    record: ProposalRecord,
    *,
    task: str,
    policy: ProjectPolicy,
    registry: OperationRegistry,
    profile: Profile,
    request_id: str,
    store: Journal,
    reader: Reader,
    auditor: Auditor,
    redactor: SecretRedactor | None = None,
    count_tokens: Counter | None = None,
    steps: int | None = None,
) -> tuple[Coverage, Cycle | None]:
    """Replay the host's saved decisions locally. Never call the model to resume observation."""
    if policy != record.plan.policy:
        raise rejected("PLANNING_POLICY_CHANGED")
    replay = Replay(record.recording)
    try:
        checked = await prepare(
            task, profile.feature, policy, registry, replay, redactor=redactor, count_tokens=count_tokens
        )
    finally:
        await replay.aclose()
    if digest(checked.plan) != digest(record.plan) or len(checked.recording.entries) != len(record.recording.entries):
        raise rejected("PLAN_CHANGED")
    coverage = assess(checked.plan, profile, registry)
    if coverage.gaps:
        return coverage, None
    request = policy.request(profile.feature.key, request_id, digest(record))

    async def checked_reader(ticket):
        sample = await reader(ticket)
        contract = policy.contract(ticket.binding.operation, ticket.binding.capability if policy.named else None)
        if contract is None or not contract.accepts(sample.value):
            raise rejected("INVALID_RESULT_TYPE")
        return sample

    return coverage, await drive(store, request, profile, checked_reader, auditor, steps=steps)
