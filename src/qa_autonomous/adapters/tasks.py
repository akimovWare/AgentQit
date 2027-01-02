"""Durable intake for the prepared, direct-observation host. One private store pair per owner."""

from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from qa_autonomous.adapters.cycles import SQLiteCycles
from qa_autonomous.adapters.planning import ProposalRecord, execute, prepare
from qa_autonomous.feature.cycle import Reader
from qa_autonomous.feature.cycle_state import Cycle, Profile
from qa_autonomous.feature.obligations import Coverage, ProjectPolicy, assess
from qa_autonomous.feature.planning import Counter
from qa_autonomous.feature.workflow import Auditor
from qa_autonomous.sdk.completion import Provider
from qa_autonomous.sdk.messages import canonical, digest, rejected
from qa_runtime.adapters.sqlite_work import SQLiteWork
from qa_runtime.errors import RuntimeFailure
from qa_runtime.registry import OperationRegistry
from qa_runtime.security import SecretRedactor
from qa_runtime.work import Card, Decision, Key, Progress, Requirement, Result, Submission, WorkState


@dataclass(frozen=True)
class Outcome:
    work: WorkState
    proposal: ProposalRecord | None = None
    coverage: Coverage | None = None
    cycle: Cycle | None = None


def ledger(state: Path) -> SQLiteWork:
    return SQLiteWork(state.with_name(state.name + ".work.db"))


# Provider exceptions can carry arbitrary strings, even in their code field.
_SAFE_REASONS = frozenset(
    [
        "SOURCE_MOVED",
        "EXISTING_CYCLE",
        "CYCLE_STORE_ERROR",
        "CORRUPT_STATE",
        "PRIVATE_STORE_REQUIRED",
        "CONTEXT_LIMIT",
        "MODEL_BUDGET",
        "MODEL_TIMEOUT",
        "MODEL_UNAVAILABLE",
        "PROVIDER_CHANGED",
        "REPLY_MISMATCH",
        "INVALID_ADVICE",
        "TOKEN_COUNT_FAILED",
        "CATALOG_BUDGET",
        "INVALID_SELECTION",
        "SENSITIVE_RESULT_SCHEMA",
        "INVALID_PREDICTIONS",
        "EMPTY_TASK",
        "UNGROUNDED_ANALYSIS",
        "INCOMPLETE_SOURCES",
        "INVALID_DRAFT",
        "UNSUPPORTED_OBLIGATION",
        "FTS5_UNAVAILABLE",
    ]
)


class _Journal(SQLiteCycles):
    """Bind the cycle ID before the first read. A missing or replaced journal cannot restart work."""

    def __init__(self, state: Path, work: SQLiteWork, key: Key):
        super().__init__(state)
        self.work = work
        self.key = key

    async def start(self, run: Cycle) -> Cycle:
        current = await super().start(run)
        await self.work.apply(
            self.key, Progress(command_id="attach", expected_version=1, execution=current.run_id, results=())
        )
        return current


def _submission(task, profile, policy, registry, provider, request_id, redactor):
    feature = profile.feature
    pins = {s.ref: s.revision for s in feature.sources}
    catalog = [registry.describe(op.id) for op in registry.operations()]
    try:
        return Submission(
            key=Key(project=profile.project, request_id=request_id),
            task=redactor.redact_text(task),
            source=feature.key,
            revision=feature.revision,
            source_hash=feature.ref,
            inputs_hash=digest([task, digest(profile), digest(policy), digest(provider.pin), digest(catalog)]),
            requirements=tuple(
                Requirement(id=o.name, source=o.source, revision=pins[o.source]) for o in feature.objectives
            ),
        )
    except ValidationError:
        raise rejected("INVALID_TASK") from None


def _results(cycle: Cycle, report: dict) -> tuple[Result, ...]:
    # Only link evidence selected by the final audit. A confirmed failure also completes work.
    names = {o.capability: o.name for o in cycle.profile.feature.objectives}
    samples = {digest(s): s.ticket.binding.capability for s in cycle.samples}
    results = []
    for check in report["audit"]["checks"]:
        if check["verdict"] in {"PASS", "FAIL"} and check.get("evidence"):
            ref = check["evidence"]["refs"][0]
            results.append(Result(card=names[samples[ref]], fact=ref))
    return tuple(results)


async def run_task(
    task: str,
    *,
    policy: ProjectPolicy,
    registry: OperationRegistry,
    profile: Profile,
    request_id: str,
    state: Path,
    provider: Provider,
    reader: Reader,
    auditor: Auditor,
    redactor: SecretRedactor | None = None,
    count_tokens: Counter | None = None,
    steps: int | None = None,
) -> Outcome:
    """The caller owns the provider. Repeating an interrupted planning call never redispatches it."""
    redactor = redactor or SecretRedactor()
    entry = _submission(task, profile, policy, registry, provider, request_id, redactor)
    key = entry.key
    work = ledger(state)
    journal = _Journal(state, work, key)
    current, new = await work.begin(entry)
    if new:
        try:
            if profile.project != policy.project:
                raise rejected("SOURCE_MOVED")
            if await journal.lookup(key.project, key.request_id):
                raise rejected("EXISTING_CYCLE")
            record = await prepare(
                task, profile.feature, policy, registry, provider, redactor=redactor, count_tokens=count_tokens
            )
            payload = record.model_dump(mode="json")
            if redactor.redact(payload) != payload:
                raise rejected("INVALID_ADVICE")
            coverage = assess(record.plan, profile, registry)
        except RuntimeFailure as error:
            # Never persist provider diagnostics, rejected text or arbitrary error fields.
            reason = (
                error.code
                if error.code in _SAFE_REASONS and redactor.redact_text(error.code) == error.code
                else "PLANNING_FAILED"
            )
            await work.apply(key, Decision(reason=reason))
            return Outcome(await work.get(key))
        cards = tuple(Card(id=r.id, stage="observe", title=r.id, requirements=(r.id,)) for r in entry.requirements)
        await work.apply(
            key,
            Decision(
                reason="COVERAGE_GAP" if coverage.gaps else None,
                cards=() if coverage.gaps else cards,
                proposal=canonical(record),
            ),
        )
        current = await work.get(key)
    if current.status == "planning":
        return Outcome(current)
    blob = await work.proposal(key)
    if blob is None:
        if current.status == "declined" and current.reason != "COVERAGE_GAP":
            return Outcome(current)
        raise rejected("CORRUPT_PROPOSAL")
    try:
        record = ProposalRecord.model_validate_json(blob)
    except ValidationError:
        raise rejected("CORRUPT_PROPOSAL") from None
    if current.status == "declined":
        return Outcome(current, record, assess(record.plan, profile, registry))
    existing = await journal.lookup(key.project, key.request_id)
    if current.execution and (existing is None or existing.run_id != current.execution):
        raise rejected("EXECUTION_CONFLICT")
    if current.version != 1 and not (existing and existing.terminal):
        raise rejected("STALE_PLAN")
    coverage, cycle = await execute(
        record,
        task=task,
        policy=policy,
        registry=registry,
        profile=profile,
        request_id=request_id,
        store=journal,
        reader=reader,
        auditor=auditor,
        redactor=redactor,
        count_tokens=count_tokens,
        steps=steps,
    )
    if cycle and cycle.terminal:
        bundle = await journal.report(key.project, key.request_id)
        await work.apply(
            key,
            Progress(
                command_id="publish",
                expected_version=1,
                execution=cycle.run_id,
                results=_results(cycle, bundle["report"]),
            ),
        )
    return Outcome(await work.get(key), record, coverage, cycle)
