"""Local search over a host-scoped catalog. No operation inputs or execution handles."""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass

from qa_autonomous.core.discovery import Candidate, Search, SearchPolicy
from qa_autonomous.sdk.messages import rejected
from qa_runtime.registry import OperationRegistry


@dataclass(frozen=True)
class RegistrySearch:
    registry: OperationRegistry

    def page(self, query: str, *, offset: int, limit: int) -> tuple[Candidate, ...]:
        result = self.registry.search_page(query, offset=offset, limit=limit, mutating=False)
        return tuple(Candidate(operation=r["id"], purpose=r["purpose"]) for r in result["operations"])


@dataclass(frozen=True)
class FullTextSearch:
    index: sqlite3.Connection

    def page(self, query: str, *, offset: int, limit: int) -> tuple[Candidate, ...]:
        # Only literal words reach MATCH. A task cannot supply FTS operators or column selectors.
        words = re.findall(r"[^\W_]+", query)
        if not words:
            return ()
        match = " OR ".join(f'"{word}"' for word in words)
        rows = self.index.execute(
            "SELECT name, purpose FROM tools WHERE tools MATCH ? ORDER BY rank, name LIMIT ? OFFSET ?",
            (match, limit, offset),
        )
        return tuple(Candidate(operation=name, purpose=purpose) for name, purpose in rows)


@contextmanager
def catalog_search(registry: OperationRegistry, policy: SearchPolicy) -> Iterator[Search]:
    """Use the project-selected implementation. SQLite FTS5 supplies BM25 ranking."""
    if policy.backend == "registry":
        yield RegistrySearch(registry)
        return
    with closing(sqlite3.connect(":memory:")) as index:
        try:
            index.execute("CREATE VIRTUAL TABLE tools USING fts5(name, purpose, parameters)")
        except sqlite3.OperationalError:
            raise rejected("FTS5_UNAVAILABLE") from None
        index.executemany(
            "INSERT INTO tools VALUES (?, ?, ?)",
            ((op.id, op.purpose, " ".join(sorted(op.parameters))) for op in registry.operations() if not op.mutating),
        )
        yield FullTextSearch(index)
