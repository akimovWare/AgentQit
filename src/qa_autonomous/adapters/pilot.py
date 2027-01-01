"""Bind an approved read-only feature to AgentQit GET observations in one QA workspace."""

from collections.abc import Callable
from dataclasses import dataclass

from qa_autonomous.adapters.agentqit import Binding, PythonReader
from qa_autonomous.core.state import after
from qa_autonomous.feature.cycle_state import Profile, Sample, Ticket
from qa_autonomous.feature.runner import Signal
from qa_autonomous.sdk.messages import Action, digest, rejected, utc_now
from qa_runtime.api import AgentQit


@dataclass(frozen=True)
class Read:
    """Only the trusted composition root supplies input values and response projections."""

    capability: str
    vector: str
    inputs: dict
    project: Callable[[dict], Signal]


class Pilot:
    def __init__(self, client: AgentQit, profile: Profile, reads: tuple[Read, ...], *, enabled: Callable[[], bool]):
        self.client = client
        self.profile = profile
        self.enabled = enabled
        self.reads = {(r.capability, r.vector): (r, digest(r.inputs)) for r in reads}
        if len(self.reads) != len(reads):
            raise rejected("AMBIGUOUS_BINDING")

    def _authorize(self, ticket: Ticket) -> None:
        if (
            not self.enabled()
            or not ticket.issued_at <= utc_now() < ticket.until
            or (ticket.subject, ticket.build) != (self.profile.subject, self.profile.build)
            or not any(c.binding == ticket.binding for c in self.profile.checks)
        ):
            raise rejected("READ_DENIED")

    async def read(self, ticket: Ticket) -> Sample:
        self._authorize(ticket)
        key = (ticket.binding.capability, ticket.vector)
        if key not in self.reads:
            raise rejected("READ_DENIED")
        read, expected = self.reads[key]
        action = Action(
            kind="propose_action",
            check_id=ticket.check,
            operation=ticket.binding.operation,
            input_refs=(ticket.subject,),
            expected_ref=ticket.scope,
        )
        reader = PythonReader(
            self.client, (Binding(action, ticket.binding.definition_sha256, expected),), lambda _: read.inputs
        )
        try:
            await reader.plan(action)
            self._authorize(ticket)
            evidence = await reader.observe(action)
            self._authorize(ticket)
            if evidence["status_code"] != 200 or not isinstance(evidence["body"], dict):
                raise rejected("INCOMPLETE_OBSERVATION")
            value = read.project(evidence["body"])
            now = utc_now()
            return Sample(
                ticket=ticket,
                value=value,
                observed_at=now,
                valid_until=after(now, 300),
                source_attempt=evidence["evidence_attempt_id"],
                source_session=evidence["session_id"],
            )
        finally:
            await reader.aclose()
