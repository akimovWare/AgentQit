"""Replay a synthetic QA journal with two obligations and a single verified receipt."""

from qa_autonomous.sdk.stages import Observation, Proposal, StageEvent, Work, project


def run() -> tuple[StageEvent | Observation, ...]:
    revision = "v3"
    journal = []

    def state(work: Work):
        return project(iter(journal), revision=revision, budget=3, work=work)

    # The host verifies the material, interprets the requirements and binds the plan.
    work = Work(turn=1, sources_ready=True, criteria_ready=True, design_ready=True, required=("hold", "count"))
    start = state(work).start()
    assert start and start.stage == "execute"
    journal.append(start)
    journal.append(
        Observation(
            kind="fact",
            role="verification",
            ref="receipt",
            stage="execute",
            check="hold",
            verifies=("hold", "count"),
            revision=revision,
            order=2,
            turn=1,
            eligible=True,
        )
    )
    decisions = state(work).decide(
        (
            Proposal(stage="execute", action="complete", check=None, reason="Both obligations have evidence."),
            Proposal(stage="explore", action="skip", check=None, reason="Only one reader exists."),
            Proposal(stage="report", action="skip", check=None, reason="Show just the receipts."),
        )
    )
    assert not decisions.rejected
    journal.extend(decisions.events)

    # A new host process can reconstruct the next step from the same verified journal.
    resumed = state(work)
    assert "report" in resumed.facts_only and resumed.next().stage == "audit"
    audit = resumed.start()
    assert audit
    journal.append(audit)
    checked = work.model_copy(update={"turn": 2, "audit_ready": True})
    journal.append(state(checked).finish("The receipt covers both checks.", ref="receipt"))
    report = state(checked).start()
    assert report and report.stage == "report"
    journal.append(report)
    return tuple(journal)


if __name__ == "__main__":
    for event in run():
        print(event.model_dump_json())
