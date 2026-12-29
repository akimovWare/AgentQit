"""One question, one ordered stream of facts. No I/O or product rules."""

from dataclasses import dataclass, replace
from typing import Self


@dataclass(frozen=True)
class Scope:
    source: str
    build: str
    entity: str


@dataclass(frozen=True)
class Fact:
    scope: Scope
    sequence: int
    ref: str
    value: str


@dataclass(frozen=True)
class Decision:
    fact: Fact
    verdict: str
    reason: str


@dataclass(frozen=True)
class Check:
    scope: Scope
    expected: str
    history: tuple[Decision, ...] = ()
    candidate: str | None = None

    @property
    def verdict(self) -> str:
        return self.history[-1].verdict if self.history else "INCONCLUSIVE"

    def observe(self, fact: Fact) -> Self:
        """A conflict opens a question. Only two subsequent matching reads can settle it."""
        if fact.scope != self.scope or not fact.ref.strip() or not fact.value.strip():
            return self
        if fact.sequence <= (self.history[-1].fact.sequence if self.history else 0):
            return self
        if any(step.fact.ref == fact.ref for step in self.history):
            return self

        candidate = None
        if not self.history and fact.value == self.expected:
            verdict, reason = "PASS", "Matches the requirement."
        elif self.history and self.verdict == "INCONCLUSIVE":
            if fact.value == self.candidate:
                verdict = "PASS" if fact.value == self.expected else "FAIL"
                reason = f"Matches {self.history[-1].fact.ref}. Both fresh reads show {fact.value}."
            else:
                verdict, reason = "INCONCLUSIVE", "One fresh read. Need another with this value."
                candidate = fact.value
        elif self.history and fact.value == self.history[-1].fact.value:
            verdict, reason = self.verdict, "Confirms the previous result."
        else:
            verdict = "INCONCLUSIVE"
            prior = self.history[-1].fact.ref if self.history else "the requirement"
            reason = f"Conflicts with {prior}. Read twice more."
        return replace(self, history=(*self.history, Decision(fact, verdict, reason)), candidate=candidate)
