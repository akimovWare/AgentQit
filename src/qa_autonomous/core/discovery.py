"""Read-only tool discovery contracts shared by role-specific planners."""

from typing import Annotated, Literal, Protocol

from pydantic import Field

from qa_autonomous.sdk.messages import Count, Message, Operation, Positive


class SearchPolicy(Message):
    mode: Literal["full", "search", "auto"]
    catalog_token_budget: Positive
    max_candidates: Positive
    backend: Literal["registry", "fts5"]
    page_size: Annotated[int, Field(ge=1, le=100)]
    max_pages: Positive
    max_queries: Positive
    max_replans: Count


class Candidate(Message):
    operation: Operation
    purpose: str


class Search(Protocol):
    def page(self, query: str, *, offset: int, limit: int) -> tuple[Candidate, ...]: ...


def search_terms(policy: SearchPolicy, terms: tuple[str, ...]) -> tuple[str, ...]:
    queries = dict.fromkeys(term.strip() for term in terms if term.strip())
    return tuple(queries)[: policy.max_queries]


def candidates(search: Search, policy: SearchPolicy, terms: tuple[str, ...]) -> tuple[Candidate, ...]:
    """Preserve backend order and combine distinct queries without duplicating tools."""
    found = {}
    for query in search_terms(policy, terms):
        for page in range(policy.max_pages):
            hits = search.page(query, offset=page * policy.page_size, limit=policy.page_size)
            for hit in hits:
                found.setdefault(hit.operation, hit)
                if len(found) == policy.max_candidates:
                    return tuple(found.values())
            if len(hits) < policy.page_size:
                break
    return tuple(found.values())
