"""Private, single-owner work contracts shared by hosts. No execution or verdict authority."""

from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure

type Id = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")]
type Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type Version = Annotated[int, Field(ge=1)]


def blocked(code: str) -> RuntimeFailure:
    return RuntimeFailure(ExitCode.BLOCKED, code, "Work command could not be applied.", source="work")


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, revalidate_instances="always")


class Key(Record):
    project: Id
    request_id: Id


class Requirement(Record):
    id: Id
    source: Id
    revision: Id


class Submission(Record):
    key: Key
    task: str = Field(min_length=1)
    source: Id
    revision: Id
    source_hash: Hash
    inputs_hash: Hash
    requirements: tuple[Requirement, ...]


class Card(Record):
    id: Id
    stage: Id
    title: str = Field(min_length=1, max_length=500)
    requirements: tuple[Id, ...] = ()
    depends_on: tuple[Id, ...] = ()
    parent: Id | None = None
    origin: Hash | None = None


class Decision(Record):
    """A private proposal can accompany a rejection. Only approved plans create cards."""

    reason: Id | None = None
    cards: tuple[Card, ...] = ()
    proposal: bytes | None = None


class Edit(Record):
    command_id: Id
    expected_version: Version


class Revision(Edit):
    reason: Id
    cards: tuple[Card, ...]


class Finding(Edit):
    parent: Id
    fact: Hash
    title: str = Field(min_length=1, max_length=500)


class Result(Record):
    card: Id
    fact: Hash


class Progress(Edit):
    """Link host-verified facts. No result is inferred for an omitted item."""

    execution: Id
    results: tuple[Result, ...]


class Receipt(Record):
    sequence: Version
    version: int = Field(ge=0)
    kind: Id
    command_id: Id
    item: Id | None = None


class WorkState(Record):
    submission: Submission
    attempt: Id
    status: Literal["planning", "declined", "planned"]
    reason: Id | None
    version: int = Field(ge=0)
    cards: tuple[Card, ...]
    execution: Id | None
    results: tuple[Result, ...]

    @property
    def open_requirements(self) -> tuple[str, ...]:
        done = {r.card for r in self.results}
        covered = {ref for card in self.cards if card.id in done for ref in card.requirements}
        return tuple(r.id for r in self.submission.requirements if r.id not in covered)

    def state(self, item: Id) -> str:
        card = next((c for c in self.cards if c.id == item), None)
        if not card:
            raise blocked("UNKNOWN_CARD")
        done = {r.card for r in self.results}
        if item in done:
            return "done"
        return "ready" if done.issuperset(card.depends_on) else "waiting"


def validate_plan(state: WorkState, cards: tuple[Card, ...], *, finding: Card | None = None) -> None:
    nodes = {c.id: c for c in cards}
    if not nodes or len(nodes) != len(cards):
        raise blocked("INVALID_CARDS")
    coverage = set()
    for c in cards:
        if len(set(c.requirements)) != len(c.requirements) or len(set(c.depends_on)) != len(c.depends_on):
            raise blocked("DUPLICATE_LINK")
        if not set(c.depends_on) <= nodes.keys() or (c.parent and c.parent not in nodes):
            raise blocked("UNKNOWN_CARD")
        coverage.update(c.requirements)
    if coverage != {r.id for r in state.submission.requirements}:
        raise blocked("REQUIREMENTS_CHANGED")
    try:
        TopologicalSorter({c.id: c.depends_on for c in cards}).prepare()
        TopologicalSorter({c.id: (c.parent,) if c.parent else () for c in cards}).prepare()
    except CycleError:
        raise blocked("CYCLIC_PLAN") from None
    # Only an explicit finding can introduce an origin. Keep resolved and derived items stable.
    done = {r.card for r in state.results}
    for previous in state.cards:
        if (previous.origin or previous.id in done) and nodes.get(previous.id) != previous:
            raise blocked("PROTECTED_CARD")
    if [c for c in cards if c.origin and c not in state.cards] != ([finding] if finding else []):
        raise blocked("UNVERIFIED_ORIGIN")
