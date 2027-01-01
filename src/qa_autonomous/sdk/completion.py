"""One structured completion. No tool handles, project credentials or execution authority."""

from __future__ import annotations

from typing import Annotated, Protocol

from pydantic import Field

from qa_autonomous.sdk.design import Fingerprint
from qa_autonomous.sdk.messages import Id, Message, Positive, Text, UniqueJSON, Usage, canonical, digest, rejected


class ProviderPin(Message):
    provider: Id
    version: Text
    model: Text


class Prompt(Message):
    turn: Positive = 1
    instructions: Text
    data: Annotated[str, Field(min_length=1, max_length=32000)]
    output_schema: Annotated[str, Field(min_length=1, max_length=16000)]


class Completion(UniqueJSON, Message):
    prompt: Fingerprint
    answer: Annotated[str, Field(min_length=1, max_length=32768)]
    usage: Usage


class Provider(Protocol):
    pin: ProviderPin

    async def complete(self, prompt: Prompt) -> Completion: ...
    async def aclose(self) -> None: ...


class Recording(UniqueJSON, Message):
    """Persist only sanitized outputs and prompt hashes. Treat recordings as private."""

    pin: ProviderPin
    entries: tuple[Completion, ...]


class Replay:
    def __init__(self, recording: Recording):
        self.pin = ProviderPin(provider="replay", version=digest(recording), model=recording.pin.model)
        self.entries = recording.entries

    async def complete(self, prompt: Prompt) -> Completion:
        entry = self.entries[prompt.turn - 1] if prompt.turn <= len(self.entries) else None
        if entry is None or entry.prompt != digest(prompt):
            raise rejected("REPLAY_MISMATCH")
        return entry.model_copy(update={"usage": Usage(input_tokens=0, output_tokens=0, meter_complete=True)})

    async def aclose(self) -> None:
        self.entries = ()


def output_schema(model: type[Message]) -> str:
    # Keep the wire schema within the structured-output subset. Validate all bounds again locally.
    def clean(item):
        if isinstance(item, list):
            return [clean(v) for v in item]
        if isinstance(item, dict):
            return {
                k: clean(v)
                for k, v in item.items()
                if k not in {"title", "pattern", "minLength", "maxLength", "maxItems", "minItems"}
            }
        return item

    return canonical(clean(model.model_json_schema())).decode()
