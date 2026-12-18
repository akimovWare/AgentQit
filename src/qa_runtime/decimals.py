"""Exact, bounded fixed-point values for opt-in HTTP JSON body parameters."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_MAX_PRECISION = 100
_FIXED_POINT = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")


def _fixed_point(value: Any) -> str:
    # The sign, leading zero and decimal point can sit outside precision.
    if not isinstance(value, str) or len(value) > _MAX_PRECISION + 3 or not _FIXED_POINT.fullmatch(value):
        raise ValueError("must be a quoted fixed-point decimal string without an exponent")
    return value


class DecimalInput(BaseModel):
    """Keep exact digits as text in plans and journals. Only the HTTP wire type varies."""

    model_config = ConfigDict(extra="forbid", strict=True)

    precision: int = Field(ge=1, le=_MAX_PRECISION)
    scale: int = Field(ge=0, le=_MAX_PRECISION)
    wire: Literal["number", "string"]
    minimum: str | None = None
    maximum: str | None = None

    @model_validator(mode="after")
    def validate_limits(self) -> DecimalInput:
        if self.scale > self.precision:
            raise ValueError("decimal scale must not exceed precision")
        for bound in (self.minimum, self.maximum):
            if bound is not None:
                self._check_digits(bound)
        if self.minimum is not None and self.maximum is not None and Decimal(self.minimum) > Decimal(self.maximum):
            raise ValueError("decimal minimum must not exceed maximum")
        return self

    def _check_digits(self, value: Any) -> str:
        text = _fixed_point(value)
        whole, _, fraction = text.removeprefix("-").partition(".")
        if len(fraction) > self.scale:
            raise ValueError(f"exceeds decimal scale {self.scale}")
        if len(whole.lstrip("0")) > self.precision - self.scale:
            raise ValueError(f"exceeds decimal precision {self.precision} at scale {self.scale}")
        return text

    def normalize(self, value: Any) -> str:
        text = self._check_digits(value)
        if self.minimum is not None and Decimal(text) < Decimal(self.minimum):
            raise ValueError("is below the decimal minimum")
        if self.maximum is not None and Decimal(text) > Decimal(self.maximum):
            raise ValueError("is above the decimal maximum")
        return text


@dataclass(frozen=True, slots=True)
class JsonDecimal:
    """An unquoted JSON number. Never accept arbitrary raw JSON fragments."""

    text: str

    def __post_init__(self) -> None:
        _fixed_point(self.text)


def decimal_body(body: Any) -> bytes | None:
    """Encode opted-in numbers, retaining standard JSON escaping for all other values."""
    if isinstance(body, JsonDecimal):
        return body.text.encode("ascii")
    if not isinstance(body, dict) or not any(isinstance(item, JsonDecimal) for item in body.values()):
        return None
    fields = []
    for key, value in body.items():
        encoded = (
            value.text
            if isinstance(value, JsonDecimal)
            else json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        )
        fields.append(f"{json.dumps(key, ensure_ascii=False)}:{encoded}")
    return ("{" + ",".join(fields) + "}").encode()
