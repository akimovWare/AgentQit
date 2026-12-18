from __future__ import annotations

import json
from decimal import Decimal

import pytest
from pydantic import ValidationError

from qa_runtime.decimals import DecimalInput, JsonDecimal, decimal_body
from qa_runtime.engine import QaRuntime
from qa_runtime.errors import RuntimeFailure
from qa_runtime.handlers.http import HttpOperationHandler
from qa_runtime.models import OperationDefinition, ParameterDefinition, Profile

SPEC = {"precision": 18, "scale": 9, "wire": "number"}
PARAMETER = {"type": "number", "location": "body", "decimal": SPEC}


@pytest.mark.parametrize(
    "changes",
    [
        {"precision": 0},
        {"precision": 101},
        {"scale": -1},
        {"scale": 19},
        {"scale": True},
        {"wire": "float"},
        {"minimum": 0.1},
        {"minimum": "0.1", "maximum": "-0.1"},
        {"maximum": "0.0000000001"},
        {"minimum": "NaN"},
    ],
)
def test_invalid_decimal_contracts_are_rejected(changes):
    with pytest.raises(ValidationError):
        DecimalInput.model_validate(SPEC | changes)


@pytest.mark.parametrize(
    "changes", [{"type": "string"}, {"location": "query"}, {"minimum": 0}, {"default": 0.1}, {"default": "1e-5"}]
)
def test_decimal_requires_exact_http_body_declaration(changes):
    with pytest.raises(ValidationError):
        ParameterDefinition.model_validate(PARAMETER | changes)


@pytest.mark.parametrize(
    "kind,parameter",
    [
        ("db-query", PARAMETER),
        ("http", {"type": "object", "location": "body", "properties": {"n": PARAMETER}}),
        ("http", {"type": "array", "location": "body", "items": PARAMETER}),
    ],
)
def test_unsupported_decimal_scopes_fail_closed(kind, parameter):
    with pytest.raises(ValidationError):
        OperationDefinition.model_validate({"id": "test", "kind": kind, "parameters": {"n": parameter}})


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("location", ["body", "credential-body"])
def test_duplicate_decimal_wire_name_is_rejected_before_dispatch(first, location):
    pairs = [("amount", PARAMETER), ("alias", {"type": "string", "location": location, "name": "amount"})]
    operation = OperationDefinition(
        id="quotes.create",
        config={"method": "POST", "service": "quotes", "path": "/quotes"},
        parameters=dict(pairs if first else reversed(pairs)),
    )
    profile = Profile.model_validate({"services": {"quotes": {"baseUrl": "https://quotes.example.invalid"}}})
    with pytest.raises(RuntimeFailure, match="shares its JSON field"):
        HttpOperationHandler(object()).compile(operation, profile)


def test_exact_inclusive_bounds_and_legacy_float_behavior():
    spec = SPEC | {"minimum": "123456789.123456788", "maximum": "123456789.123456789"}
    param = ParameterDefinition.model_validate(PARAMETER | {"decimal": spec})
    for text in (spec["minimum"], spec["maximum"]):
        assert QaRuntime._normalize_param(text, param) == text
    for text in ("123456789.123456787", "123456789.123456790"):
        with pytest.raises(ValueError):
            QaRuntime._normalize_param(text, param)
    plain = ParameterDefinition(type="number")
    assert QaRuntime._normalize_param(spec["maximum"], plain) == 123456789.12345679
    assert "decimal" not in plain.model_dump(by_alias=True)


def test_less_than_compares_adjacent_exact_values_without_rounding():
    lower = PARAMETER | {"lessThan": "upper"}
    operation = OperationDefinition(id="range", parameters={"lower": lower, "upper": PARAMETER})
    bounds = {"lower": "123456789.123456788", "upper": "123456789.123456789"}
    QaRuntime._validate_parameter_relations(operation, bounds)
    with pytest.raises(RuntimeFailure, match="must be less than"):
        QaRuntime._validate_parameter_relations(operation, bounds | {"lower": bounds["upper"]})
    with pytest.raises(ValidationError, match="two decimal parameters"):
        OperationDefinition(id="range", parameters={"lower": lower, "upper": {"type": "number"}})


def test_decimal_digits_are_bounded_and_json_neighbors_are_escaped():
    smallest = "-0." + "0" * 99 + "1"
    assert DecimalInput(precision=100, scale=100, wire="number").normalize(smallest) == smallest
    assert DecimalInput(precision=2, scale=0, wire="number").normalize("-99") == "-99"
    neighbors = {'a"b': ["123", "quoted\\text", "☃", 42, True, None], "ordinary": 2.5}
    body = decimal_body({"amount": JsonDecimal("-0.0100"), **neighbors})
    assert b'"amount":-0.0100' in body
    assert json.loads(body, parse_float=Decimal) == {"amount": Decimal("-0.0100"), **neighbors}
    assert decimal_body(neighbors) is None
    for invalid in ('0,"extra":1', "+1", "1.", ".01", "01", " 0", "1e99999", "1" * 104):
        with pytest.raises(ValueError):
            JsonDecimal(invalid)
