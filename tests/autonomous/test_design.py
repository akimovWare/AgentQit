"""Check requirements, deltas, coverage, revisions and bounded refinement independently."""

import json
from itertools import combinations, product
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from qa_autonomous.feature.design import TableDesigner, design, review, vectors
from qa_autonomous.sdk.design import Factor, Feature, Objective, Proposal
from qa_cli.app import app
from qa_runtime.errors import RuntimeFailure

EXAMPLE = Path(__file__).parents[2] / "examples/autonomous/pass-check.json"


@pytest.fixture
def feature():
    return Feature.model_validate_json(EXAMPLE.read_bytes())


@pytest.mark.anyio
async def test_matrix_has_both_sides_of_every_cut(feature):
    result = await design(feature, TableDesigner())
    assert result.iterations == 1 and not result.gaps
    assert len(result.proposal.cases) == 6
    assert len({c.vector.key for c in result.proposal.cases}) == 6
    assert [r[2] for r in result.reused if r[1] == "update"] == ["prior1"]
    assert sum(c.technique == "boundary" for c in result.proposal.cases) == 2
    assert "five" in result.analysis.summary
    assert "five" not in result.analysis.requirements[0].behavior


@pytest.mark.anyio
async def test_feedback_supplies_actual_gap_and_terminates_on_no_progress(feature):
    class Forgetful(TableDesigner):
        retry = True

        async def propose(self, feature, analysis, feedback):
            answer = await super().propose(feature, analysis, feedback)
            if feedback:
                assert len(feedback.previous.cases) == 5
                assert feedback.gaps[0].missing == answer.cases[-1].vector
                if self.retry:
                    return answer
            return Proposal(cases=answer.cases[:-1])

    model = Forgetful()
    result = await design(feature, model)
    assert result.iterations == 2 and not result.gaps
    model.retry = False
    result = await design(feature, model)
    assert result.iterations == 2
    assert [g.reason for g in result.gaps] == ["missing_vector"]


@pytest.mark.anyio
async def test_unknowns_and_duplicates_are_not_coverage(feature):
    result = await design(feature, TableDesigner())
    a, b, c, d, e, f = result.proposal.cases
    altered = Proposal(
        cases=(
            a,
            a,
            b,
            c,
            d.model_copy(update={"vector": None}),
            e.model_copy(update={"requirement": "fiction"}),
            f.model_copy(update={"capabilities": ("other",)}),
        )
    )
    assert {g.reason for g in review(feature, result.analysis, altered)} == {
        "duplicate_vector",
        "duplicate_case",
        "missing_vector",
        "unbound_oracle",
        "unknown_requirement",
        "invalid_binding",
    }
    blocked = await design(feature.model_copy(update={"incomplete": True}), TableDesigner())
    assert blocked.gaps[0].reason == "incomplete_sources"
    with pytest.raises(RuntimeFailure, match="cannot authorize"):
        review(feature, result.analysis.model_copy(update={"changes": ("fake",)}), result.proposal)


def test_pinned_oracle_cannot_come_from_implementation(feature):
    data = feature.model_dump(mode="json")
    data["objectives"][0]["source"] = "mr1"
    with pytest.raises(ValidationError):
        Feature.model_validate_json(json.dumps(data))
    with pytest.raises(ValidationError):
        Factor(name="margin", location="input", levels=(1, 3, 5), boundary=3)


def test_pair_cover_and_hard_upper_bound():
    factors = tuple(Factor(name=f"f{i}", location="input", levels=(0, 1, 2)) for i in range(5))
    obj = Objective(name="discount", source="policy", capability="read", factors=factors, coverage="pairwise")
    cases = list(vectors(obj))
    assert 9 <= len(cases) < 3**5
    for i, j in combinations(range(5), 2):
        assert {(case.values[i].value, case.values[j].value) for case in cases} == set(product(range(3), repeat=2))
    with pytest.raises(RuntimeFailure):
        list(vectors(obj.model_copy(update={"coverage": "all"})))


def test_cli_design(tmp_path):
    result = CliRunner().invoke(app, ["auto", "design", str(EXAMPLE), "--output", "json"])
    data = json.loads(result.stdout)
    assert data["exit_code"] == 0
    assert data["result"]["executed"] is False
    assert len(data["result"]["design"]["proposal"]["cases"]) == 6
    invalid = tmp_path / "brief"
    invalid.write_bytes(b"not-json")
    result = CliRunner().invoke(app, ["auto", "design", str(invalid), "--output", "json"])
    assert json.loads(result.stdout)["error"]["code"] == "INVALID_REQUEST"


@pytest.mark.anyio
async def test_progress_can_take_more_than_three_proposals(feature):
    class Gradual(TableDesigner):
        async def propose(self, feature, analysis, feedback):
            candidate = await super().propose(feature, analysis, feedback)
            take = 1 if feedback is None else len(feedback.previous.cases) + 1
            return Proposal(cases=candidate.cases[:take])

    completed = await design(feature, Gradual())
    assert completed.iterations == 6 and not completed.gaps
    limited = await design(feature, Gradual(), attempts=2)
    assert limited.iterations == 2 and limited.gaps


@pytest.mark.anyio
async def test_cosmetic_changes_do_not_restart_refinement(feature):
    class Rewrite(TableDesigner):
        async def propose(self, feature, analysis, feedback):
            candidate = await super().propose(feature, analysis, feedback)
            first = candidate.cases[0].model_copy(update={"title": "First" if feedback is None else "Second"})
            return Proposal(cases=(first,))

    stopped = await design(feature, Rewrite())
    assert stopped.iterations == 2 and stopped.gaps


@pytest.mark.anyio
@pytest.mark.parametrize("updated", [False, True], ids=["stale-factors", "reviewed-factors"])
async def test_requirement_changes_from_three_to_ten_credits(updated):
    # The independent reference comes from the revised acceptance criterion.
    # Full coverage of a supplied factor table alone cannot establish it.
    brief = json.loads(EXAMPLE.read_bytes())
    brief["sources"][0].update(
        revision="r5",
        excerpt="An evening tour requires a pass and at least 10 remaining credits.",
    )
    brief["sources"][1].update(revision="b18", excerpt="The credit threshold changed from 3 to 10.")
    if updated:
        brief["objectives"][0]["factors"][0].update(boundary=10, levels=[9, 10, 11])
    feature = Feature.model_validate_json(json.dumps(brief))
    result = await design(feature, TableDesigner())
    with_pass = set()
    for case in result.proposal.cases:
        values = {item.name: item.value for item in case.vector.values}
        if values["passes"] == 1:
            with_pass.add(values["credits"])
    missing = {9, 10, 11} - with_pass
    if updated:
        assert not missing and not result.gaps
    else:
        assert missing == {9, 10, 11}
