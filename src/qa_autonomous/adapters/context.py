"""Assemble a scoped QA turn from authoritative local records without exposing the full audit."""

from collections.abc import Awaitable, Callable
from pathlib import Path

from pydantic import ValidationError

from qa_autonomous.adapters.cycles import SQLiteCycles
from qa_autonomous.adapters.tasks import ledger
from qa_autonomous.feature.context import ContextPolicy, Turn, project_context
from qa_autonomous.feature.obligations import ProposalRecord
from qa_autonomous.feature.planning import Counter
from qa_autonomous.sdk.messages import rejected
from qa_runtime.security import SecretRedactor
from qa_runtime.work import Dispatch, Fence, Key


async def task_context(
    state: Path,
    *,
    request_id: str,
    item: str,
    policy: ContextPolicy,
    fence: Fence | None = None,
    redactor: SecretRedactor | None = None,
    count_tokens: Counter | None = None,
) -> Turn:
    """Return a private host result. Only window.data is a model input."""
    try:
        key = Key(project=policy.project, request_id=request_id)
    except ValidationError:
        raise rejected("INVALID_TASK") from None
    work = ledger(state)
    current = await work.get(key)
    if not current.execution or current.status != "planned":
        raise rejected("CONTEXT_UNAVAILABLE")
    journal = SQLiteCycles(state)
    cycle = await journal.lookup(key.project, key.request_id)
    if not cycle:
        raise rejected("CONTEXT_UNAVAILABLE")
    if cycle.terminal:
        await journal.report(key.project, key.request_id)
    try:
        record = ProposalRecord.model_validate_json(await work.proposal(key))
    except ValidationError:
        raise rejected("CORRUPT_PROPOSAL") from None
    if current != await work.get(key):
        raise rejected("STALE_CONTEXT")
    return project_context(
        current,
        cycle,
        record,
        policy,
        item=item,
        fence=fence,
        now=journal.clock(),
        redactor=redactor or SecretRedactor(),
        counter=count_tokens,
    )


async def brief_worker[T](
    state: Path,
    *,
    request_id: str,
    policy: ContextPolicy,
    fence: Fence,
    command_id: str,
    receive: Callable[[str], Awaitable[T]],
    redactor: SecretRedactor | None = None,
    count_tokens: Counter | None = None,
) -> T:
    """Deliver one bounded decision packet to a host-approved worker outside the transaction."""
    try:
        key = Key(project=policy.project, request_id=request_id)
    except ValidationError:
        raise rejected("INVALID_TASK") from None
    work = ledger(state)
    current = await work.get(key)
    grant = next((a for a in current.assignments if a.fence == fence), None)
    if not grant:
        raise rejected("STALE_WORKER")
    if grant.phase != "reserved":
        raise rejected("ALREADY_DISPATCHED")
    if not grant.reserve.calls or not grant.reserve.tokens:
        raise rejected("INSUFFICIENT_BUDGET")
    policy = policy.model_copy(update={"max_units": min(policy.max_units, grant.reserve.tokens)})
    turn = await task_context(
        state,
        request_id=request_id,
        item=fence.item,
        policy=policy,
        fence=fence,
        redactor=redactor,
        count_tokens=count_tokens,
    )
    if turn.window.data is None:
        raise rejected("CONTEXT_LIMIT")
    try:
        dispatch = Dispatch(command_id=command_id, fence=fence, context_hash=turn.fingerprint)
    except ValidationError:
        raise rejected("INVALID_DISPATCH") from None
    if not await work.dispatch(key, dispatch):
        raise rejected("ALREADY_DISPATCHED")
    return await receive(turn.window.data)
