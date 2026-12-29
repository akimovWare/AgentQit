"""Build a proposal using only the public SDK and synthetic observatory rules."""

from qa_autonomous.sdk import SubmitPlan


def proposal() -> SubmitPlan:
    return SubmitPlan(
        kind="submit_plan",
        criteria=(
            {
                "criterion_id": "availability",
                "source_refs": ("hours",),
                "expectation": "Only open slots may be reserved.",
                "mandatory": True,
                "rule_ref": "opening-hours",
            },
        ),
        checks=tuple(
            {
                "check_id": slot,
                "criterion_ids": ("availability",),
                "risk": "The preview may ignore opening hours.",
                "technique": "partition",
                "precondition_refs": (),
                "action_refs": ("preview",),
                "prerequisites": prerequisites,
                "expected_refs": (expected,),
                "within_seconds": 30,
            }
            for slot, prerequisites, expected in (("open", (), "allow"), ("closed", ("open",), "deny"))
        ),
    )


if __name__ == "__main__":
    wire = proposal().model_dump_json(indent=2)
    assert SubmitPlan.model_validate_json(wire).checks[1].prerequisites == ("open",)
    print(wire)
