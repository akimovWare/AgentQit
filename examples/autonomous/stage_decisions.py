"""One plan, a verified receipt shared by two checks and a separate review."""

from qa_autonomous.sdk.stages import Observation, Proposal, Work, project


def run():
    work = Work(
        turn=1, sources_ready=True, criteria_ready=True, has_plan=True, design_ready=True, required=("hold", "count")
    )
    start = project((), revision="v3", budget=3, work=work)
    plan = start.plan()
    planned = project(plan.events, revision="v3", budget=3, work=work)
    execution = planned.advance()
    assert execution.next.targets == ("hold", "count")

    receipt = Observation(
        kind="fact",
        role="verification",
        ref="receipt",
        stage="execute",
        check="hold",
        verifies=execution.next.targets,
        revision="v3",
        order=len(plan.events) + len(execution.events) + 1,
        turn=2,
        eligible=True,
    )
    journal = (*plan.events, *execution.events, receipt)
    state = project(journal, revision="v3", budget=2, work=work.model_copy(update={"turn": 2}))
    proposals = (
        Proposal(stage="explore", action="skip", check=None, reason="Only one reader exists."),
        Proposal(stage="report", action="skip", check=None, reason="Show just the receipts."),
    )
    turn = state.advance(proposals, finish=True)
    assert turn.review_required and turn.next.stage == "audit"
    journal += turn.events

    # Only the host can supply a verified result from an independent review.
    reviewed = work.model_copy(update={"turn": 3, "audit_ready": True})
    resumed = project(journal, revision="v3", budget=1, work=reviewed)
    assert "report" in resumed.facts_only
    journal += (resumed.finish("Both checks match the verified receipt.", ref=receipt.ref),)
    report = project(journal, revision="v3", budget=1, work=reviewed).start()
    assert report and report.stage == "report"
    return (*journal, report)


if __name__ == "__main__":
    for event in run():
        print(event.model_dump_json())
