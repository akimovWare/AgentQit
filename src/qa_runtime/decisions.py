"""Host-side rules for a sequence of decisions and scoped observations, independent of QA."""

from typing import Annotated, Literal

from pydantic import Field, JsonValue

from qa_runtime.work import Budget, Hash, Id, Record, Seconds, Units, Version, blocked


class Limits(Record):
    budget: Budget
    repairs: Units
    max_stalls: Version
    timeout: Seconds
    context_units: Version
    freshness: Seconds


class Choice(Record):
    """The provider may select a named action. Inputs remain in the host."""

    fact: Id
    rule: Id
    action: Id
    refs: tuple[Id, ...]


class Reply(Record):
    choice: Choice | None
    tokens: Units
    prompt: Hash


class ReadHalt(Record):
    """A known stop before collecting evidence. Unknown dispatches must remain reserved."""

    reason: Id
    sent: bool


class Reading(Record):
    """Projected fields only, with references to the original trusted receipt."""

    session: Id
    attempt: Id
    status: Annotated[int, Field(ge=100, le=599)]
    fields: dict[str, JsonValue]
    gaps: tuple[Id, ...]


class Observation(Reading):
    ref: Id
    action: Id
    at: Units


class Assessment(Record):
    fact: Id
    rule: Id
    state: Literal["open", "confirm", "resolved", "discrepancy"]
    reason: Id
    refs: tuple[Id, ...]
    actions: tuple[Id, ...]


class Refusal(Record):
    fact: Id
    rule: Id
    reason: Id
    allowed: tuple[Id, ...]
    refs: tuple[Id, ...]


class Step(Record):
    at: Units
    used: Budget
    reply: Reply | None = None
    refusal: Refusal | None = None
    observation: Observation | None = None
    stop: Id | None = None
    confirmation: bool = False


class Checkpoint(Record):
    version: Version
    available: Budget
    steps: tuple[Step, ...]
    finished: bytes | None = None
    pending: Id | None = None

    @property
    def observations(self) -> tuple[Observation, ...]:
        return tuple(s.observation for s in self.steps if s.observation)

    @property
    def refused(self) -> int:
        return sum(s.refusal is not None for s in self.steps)

    @property
    def selected(self) -> Choice | None:
        last = self.steps[-1] if self.steps else None
        if last and last.reply and not last.refusal:
            return last.reply.choice
        return None


def check_choice(
    choice: Choice | None, assessments: tuple[Assessment, ...], history: tuple[Observation, ...]
) -> Refusal | None:
    """Validate the entire current scope again after each proposal, including repairs."""
    if not assessments:
        raise blocked("EMPTY_SCOPE")
    target = next((a for a in assessments if choice and a.fact == choice.fact), None)
    outstanding = [a for a in assessments if a.state in {"open", "confirm"}]
    current = target or (outstanding or assessments)[0]

    def reject(reason, fact=current):
        return Refusal(fact=fact.fact, rule=fact.rule, reason=reason, allowed=fact.actions, refs=fact.refs)

    if not choice:
        return reject("INVALID_DECISION")
    if not target:
        return reject("UNKNOWN_FACT")
    if target.rule != choice.rule:
        return reject("RULE_MISMATCH")
    if len(set(choice.refs)) != len(choice.refs) or not set(choice.refs) <= {o.ref for o in history}:
        return reject("INVALID_REFERENCE")
    if history and history[-1].ref not in choice.refs:
        return reject("LATEST_REFERENCE_REQUIRED")
    if choice.action == "finish":
        if outstanding:
            return reject("MISSING_OBLIGATION", outstanding[0])
    elif choice.action not in target.actions:
        return reject("ACTION_NOT_ALLOWED", current if current.actions or not outstanding else outstanding[0])
    return None


def stalled(history: tuple[Observation, ...], assessments: tuple[Assessment, ...], limit: int) -> bool:
    """Compare projected content, never timestamps, trace IDs or receipt IDs."""
    if not history:
        return False
    last = history[-1]
    if not any(last.action in a.actions for a in assessments):
        return False
    # A new independent observation can be necessary to confirm a discrepancy.
    if last.status == 200 and any(
        a.state == "confirm" and a.reason == "REPEAT_REQUIRED" and last.action in a.actions for a in assessments
    ):
        return False
    count = 0
    for obs in reversed(history):
        if obs.action != last.action:
            continue
        if (obs.status, obs.gaps, obs.fields) != (last.status, last.gaps, last.fields):
            break
        count += 1
    return count >= limit
