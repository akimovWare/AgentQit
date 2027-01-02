"""QA comparisons operate on projected fields, never on raw responses or model conclusions."""

import pytest

from qa_autonomous.feature.collections import PageRules, PageWindow, assess_page, project
from qa_runtime.decisions import Observation
from qa_runtime.errors import RuntimeFailure

RULES = PageRules(
    project="library",
    build="b2",
    rule="shelf",
    revision="r1",
    requirement="Verify the same shelf.",
    subject=3,
    members=(3, 4),
    total=12,
    children="books",
    owner="shelf",
)
ROW = {"id": 3, "books": [{"shelf": 3, "id": 101}, {"shelf": 3, "id": 102}]}


def observe(n, action, body, rules=RULES):
    result = project(rules, action, status=200, body=body, session=f"S{n}", attempt=f"A{n}")
    return Observation(**result.model_dump(), at=100 + n, action=action, ref=f"R{n}")


def page(n, row=ROW, total=12, other=4):
    return observe(n, "page", {"content": [row, {"id": other}], "totalElements": total})


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        ({"id": 3}, "MISSING_CHILDREN"),
        ({"id": 3, "books": None}, "MISSING_CHILDREN"),
        ({"id": 3, "books": [{"id": 1}]}, "MISSING_OWNER"),
        ({"id": 3, "books": [{"id": 101, "shelf": 4}]}, "WRONG_OWNER"),
        ({"id": 3, "books": [{"id": True, "shelf": 3}]}, "INVALID_CHILD"),
        ({"id": 3, "books": ROW["books"] * 2}, "DUPLICATE_CHILD"),
        ({"id": 5, "books": []}, "WRONG_SUBJECT"),
        ({"id": 4, "books": []}, "DUPLICATE_MEMBER"),
    ],
)
def test_bad_nested_evidence_points_to_receipts_and_never_means_an_empty_collection(row, reason):
    readings = (observe(1, "detail", ROW), page(2, row))
    assert "children" not in readings[1].fields
    check = assess_page(RULES, readings, 103, 15)[0]
    assert check.state == "open" and check.reason == reason and check.refs == ("R1", "R2")
    assert check.actions == ("page",)


def test_subject_projection_child_order_and_distinct_page_signals():
    detail = observe(1, "detail", {**ROW, "books": list(reversed(ROW["books"]))})
    bad = page(2, total=11, other=8)
    initial = assess_page(RULES, (detail, bad), 104, 20)
    assert [c.state for c in initial] == ["resolved", "confirm", "confirm"]
    assert initial[1].actions == initial[2].actions == ("page",)
    after = assess_page(RULES, (detail, bad, page(3, total=11, other=8)), 104, 20)
    assert [c.state for c in after] == ["resolved", "discrepancy", "discrepancy"]
    missing = assess_page(RULES, (detail, page(2, total=True)), 104, 20)
    assert missing[2].reason == "MISSING_TOTAL" and missing[0].state == missing[1].state == "resolved"


def test_confirmation_needs_a_fresh_pair_and_cannot_use_a_duplicate_receipt():
    detail = observe(1, "detail", ROW)
    mismatch = page(2, {"id": 3, "books": []})
    repeat = observe(3, "detail", ROW)
    pending = assess_page(RULES, (detail, mismatch, repeat), 105, 20)[0]
    assert pending.state == "confirm" and pending.actions == ("page",)
    stale = assess_page(RULES, (detail, mismatch, repeat), 107, 5)[0]
    assert stale.reason == "STALE_EVIDENCE" and stale.state == "open"
    with pytest.raises(RuntimeFailure) as err:
        assess_page(RULES, (detail, mismatch, repeat, mismatch), 105, 20)
    assert err.value.code == "DUPLICATE_RECEIPT"


@pytest.mark.parametrize(
    ("change", "gap"),
    [
        ({"page": False}, "MISSING_PAGE_COORDINATES"),
        ({"page": 2}, "WRONG_PAGE"),
        ({"size": 8}, "WRONG_PAGE"),
        ({"content": [ROW, {"id": 4}, {"id": 5}]}, "PAGE_OVERFLOW"),
    ],
)
def test_wrong_page_is_a_gap_even_if_it_includes_the_subject(change, gap):
    rule = RULES.model_copy(update={"window": PageWindow(number=0, size=2)})
    body = {"content": [ROW, {"id": 4}], "page": 0, "size": 2, "totalElements": 12, **change}
    reading = observe(1, "page", body, rule)
    assert not reading.fields and reading.gaps == (gap,)
    checks = assess_page(rule, (reading,), 103, 20)
    assert all(c.state == "open" and c.reason == gap and c.refs == ("R1",) for c in checks)


@pytest.mark.parametrize("ordered", [True, False])
def test_order_only_matters_when_required(ordered):
    rule = RULES.model_copy(update={"ordered_members": ordered})
    response = observe(1, "page", {"content": [{"id": 4}, ROW], "totalElements": 12}, rule)
    check = assess_page(rule, (response,), 102, 20)[1]
    assert check.state == ("confirm" if ordered else "resolved")
