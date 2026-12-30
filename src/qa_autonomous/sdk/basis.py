"""Select a fresh basis from ordered, host-verified events."""

from collections.abc import Collection, Iterable
from typing import Literal

from qa_autonomous.sdk.messages import Id, Message, Positive

RefKind = Literal["fact", "question"]


class Basis(Message):
    """A host projection. Order is the original event position, eligibility is current."""

    kind: RefKind
    ref: Id
    check: Id | None
    revision: Id
    order: Positive
    eligible: bool


def fresh_bases(
    events: Iterable[Basis],
    *,
    check: str | None,
    revision: str,
    after: int | None,
    used: Collection[str] = (),
    kind: RefKind | None = None,
) -> tuple[str, ...]:
    """Return unambiguous references in event order, strictly after a host decision."""
    if type(after) is not int or after < 0:
        return ()
    positions = {}
    for event in events:
        if (
            event.ref not in positions
            and (kind is None or event.kind == kind)
            and event.check == check
            and event.revision == revision
            and event.eligible
            and event.order > after
            and event.ref not in used
        ):
            positions[event.ref] = event.order
        else:
            positions[event.ref] = 0
    return tuple(sorted((ref for ref, order in positions.items() if order), key=positions.__getitem__))


def fresh_basis(
    ref: str,
    events: Iterable[Basis],
    *,
    check: str | None,
    revision: str,
    after: int | None,
    used: Collection[str] = (),
) -> bool:
    """Check one reference without indexing the rest of the journal."""
    matching = (event for event in events if event.ref == ref)
    return bool(fresh_bases(matching, check=check, revision=revision, after=after, used=used))
