"""Independent QA evidence for a detail GET and a page GET over the same subject."""

from typing import Literal, Self

from pydantic import model_validator

from qa_autonomous.sdk.messages import Count, Id, Message, Positive, Text, UniqueJSON, rejected
from qa_runtime.decisions import Assessment, Observation, Reading


class PageWindow(Message):
    """Optional response coordinates for a pinned page request."""

    number: Count
    size: Positive
    number_field: Id = "page"
    size_field: Id = "size"

    def gap(self, body, rows):
        for key, value in ((self.number_field, self.number), (self.size_field, self.size)):
            if not _id(body.get(key)):
                return "MISSING_PAGE_COORDINATES"
            if body[key] != value:
                return "WRONG_PAGE"
        if isinstance(rows, list) and len(rows) > self.size:
            return "PAGE_OVERFLOW"
        return None


class PageRules(UniqueJSON, Message):
    project: Id
    build: Id
    rule: Id
    revision: Id
    requirement: Text
    subject: Count
    members: tuple[Count, ...]
    total: Count
    children: Id
    owner: Id | None
    reference: tuple[Count, ...] | None = None
    window: PageWindow | None = None
    ordered_members: bool = False
    identifier: Id = "id"
    content: Id = "content"
    count_field: Id = "totalElements"

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.window:
            fields = {self.content, self.count_field, self.window.number_field, self.window.size_field}
            if len(fields) != 4 or len(self.members) > self.window.size:
                raise ValueError("Use distinct page fields and a valid page size")
        if (
            not self.requirement.strip()
            or self.identifier in (self.children, self.owner)
            or self.content == self.count_field
            or self.subject not in self.members
            or self.total < len(self.members)
            or len(set(self.members)) != len(self.members)
            or (self.reference is not None and len(set(self.reference)) != len(self.reference))
        ):
            raise ValueError("Use a pinned subject, distinct IDs and a consistent page")
        return self

    @property
    def facts(self) -> tuple[str, ...]:
        return ("consistency", "members", "total") + (("reference",) if self.reference is not None else ())


def _id(value):
    return type(value) is int and value >= 0


def _children(rule, row, fields, gaps):
    items = row.get(rule.children)
    if not isinstance(items, list):
        gaps.append("MISSING_CHILDREN")
        return
    ids = []
    for child in items:
        if not isinstance(child, dict) or not _id(child.get(rule.identifier)):
            gaps.append("INVALID_CHILD")
            return
        if rule.owner is not None:
            owner = child.get(rule.owner)
            if not _id(owner) or owner != rule.subject:
                gaps.append("WRONG_OWNER" if owner is not None else "MISSING_OWNER")
                return
        ids.append(child[rule.identifier])
    if len(set(ids)) != len(ids):
        gaps.append("DUPLICATE_CHILD")
        return
    fields["children"] = sorted(ids)


def project(
    rule: PageRules, action: Literal["detail", "page"], *, status: int, body: object, session: str, attempt: str
) -> Reading:
    """Never persist raw bodies or unrelated rows. Missing arrays differ from empty arrays."""
    fields = {}
    gaps = []
    if action not in ("detail", "page"):
        raise rejected("READ_DENIED")
    if status != 200:
        gaps.append(f"HTTP_{status}")
    elif not isinstance(body, dict):
        gaps.append("INVALID_BODY")
    elif action == "detail":
        if not _id(body.get(rule.identifier)) or body[rule.identifier] != rule.subject:
            gaps.append("WRONG_SUBJECT")
        else:
            _children(rule, body, fields, gaps)
    else:
        rows = body.get(rule.content)
        if rule.window and (gap := rule.window.gap(body, rows)):
            gaps.append(gap)
        elif not isinstance(rows, list) or any(
            not isinstance(r, dict) or not _id(r.get(rule.identifier)) for r in rows
        ):
            gaps.append("INVALID_PAGE")
        else:
            members = [r[rule.identifier] for r in rows]
            if len(set(members)) != len(members):
                gaps.append("DUPLICATE_MEMBER")
            elif rule.subject not in members:
                gaps.append("WRONG_SUBJECT")
            else:
                fields["members"] = members if rule.ordered_members else sorted(members)
                _children(rule, rows[members.index(rule.subject)], fields, gaps)
                if _id(body.get(rule.count_field)):
                    fields["total"] = body[rule.count_field]
                else:
                    gaps.append("MISSING_TOTAL")
    return Reading(session=session, attempt=attempt, status=status, fields=fields, gaps=tuple(gaps))


def _assess(rule, fact, history, now, freshness):
    needs = {"consistency": ("detail", "page"), "members": ("page",), "total": ("page",), "reference": ("detail",)}[
        fact
    ]
    field = fact if fact in ("members", "total") else "children"
    latest = {}
    first = None
    first_refs = ()
    gaps = {}
    relevant = []

    def finding(state, reason, actions=(), refs=None):
        return Assessment(
            fact=fact,
            rule=rule.rule,
            state=state,
            reason=reason,
            refs=tuple(relevant) if refs is None else refs,
            actions=actions,
        )

    for obs in history:
        if obs.action not in needs:
            continue
        relevant.append(obs.ref)
        if not obs.at <= now < obs.at + freshness or field not in obs.fields:
            latest.pop(obs.action, None)
            if not obs.at <= now < obs.at + freshness:
                gaps[obs.action] = "STALE_EVIDENCE"
            elif field == "total" and "MISSING_TOTAL" in obs.gaps:
                gaps[obs.action] = "MISSING_TOTAL"
            else:
                gaps[obs.action] = next(iter(obs.gaps), "MISSING_FIELD")
            continue
        latest[obs.action] = obs
        gaps.pop(obs.action, None)
        if len(latest) != len(needs):
            continue
        values = tuple(latest[k].fields[field] for k in needs)
        refs = tuple(latest[k].ref for k in needs)
        if fact == "consistency":
            match = values[0] == values[1]
        elif fact == "reference":
            match = values[0] == sorted(rule.reference)
        elif fact == "members":
            match = values[0] == (list(rule.members) if rule.ordered_members else sorted(rule.members))
        else:
            match = values[0] == rule.total
        if first is not None:
            if values != first:
                return finding("open", "CONFLICTING_EVIDENCE", refs=first_refs + refs)
            return finding("discrepancy", "REPRODUCED", refs=first_refs + refs)
        if not match:
            first, first_refs = values, refs
            latest.clear()
    missing = tuple(k for k in needs if k not in latest)
    if first is not None:
        return finding("confirm", next(iter(gaps.values()), "REPEAT_REQUIRED"), missing)
    if missing:
        return finding("open", next(iter(gaps.values()), "NOT_OBSERVED"), missing)
    return finding("resolved", "MATCH", refs=tuple(latest[k].ref for k in needs))


def assess_page(rule: PageRules, history: tuple[Observation, ...], now: int, freshness: int) -> tuple[Assessment, ...]:
    if len({(r.session, r.attempt) for r in history}) != len(history):
        raise rejected("DUPLICATE_RECEIPT")
    return tuple(_assess(rule, f, history, now, freshness) for f in rule.facts)
