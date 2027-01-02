"""Project-owned contracts for the scalar signals returned by trusted readers."""

from typing import Literal, Self

from pydantic import Field, model_validator

from qa_autonomous.feature.runner import Signal
from qa_autonomous.sdk.messages import Id, Message, Operation, Text, UniqueJSON


class ResultContract(Message):
    operation: Operation
    signal: Id | None = Field(default=None, exclude_if=lambda value: value is None)
    type: Literal["boolean", "integer", "string"]
    description: Text
    enum: tuple[Id, ...] = ()

    @model_validator(mode="after")
    def valid(self) -> Self:
        if (
            not self.description.strip()
            or (self.enum and self.type != "string")
            or len(set(self.enum)) != len(self.enum)
        ):
            raise ValueError("Use a description and distinct codes for string signals only")
        return self

    def accepts(self, value: Signal) -> bool:
        # In particular, True is not the integer 1.
        kind = {"boolean": bool, "integer": int, "string": str}[self.type]
        return type(value) is kind and (not self.enum or value in self.enum)

    def schema_for_prediction(self) -> dict:
        signal = {"type": self.type}
        if self.enum:
            signal["enum"] = list(self.enum)
        return {"anyOf": [signal, {"type": "null"}]}


class Predictions(UniqueJSON, Message):
    """Null means that the sources do not establish the expected value."""

    values: dict[str, Signal | None]
