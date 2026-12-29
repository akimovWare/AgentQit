"""Choose an allowed preview using only the supplied references."""

from qa_autonomous.sdk import Action, Decision, Reply, Step, Usage


class Meadow:
    async def decide(self, step: Step) -> Reply:
        rule = next(fact.ref for fact in step.facts if fact.kind == "requirement")
        proposal = Action(
            kind="propose_action",
            operation=step.operations[0],
            check_id=step.checks[0],
            input_refs=(step.input_refs[0],),
            expected_ref=rule,
        )
        return Reply(
            schema="qa.reply/v1",
            **step.address(),
            decision=Decision(schema="qa.decision/v1", plan_version=step.plan_version, proposal=proposal),
            usage=Usage(input_tokens=0, output_tokens=0, meter_complete=True),
        )

    async def aclose(self) -> None:
        """This example owns no resources."""


def create(services) -> Meadow:
    return Meadow()
