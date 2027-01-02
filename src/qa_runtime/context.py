"""Select complete fields in host priority order. Never cut JSON or silently lose an omission."""

from collections.abc import Callable
from dataclasses import dataclass

from qa_runtime.work import blocked


@dataclass(frozen=True)
class Window:
    data: str | None
    units: int
    omitted: tuple[str, ...]


def fit_window(
    *,
    fields: tuple[str, ...],
    render: Callable[[tuple[str, ...]], str],
    limit: int,
    counter: Callable[[str], int] | None = None,
) -> Window:
    """Measure the final serialized packet including markers, with a project-provided ceiling."""
    if type(limit) is not int or limit < 1:
        raise blocked("INVALID_CONTEXT_LIMIT")
    for n in range(len(fields), -1, -1):
        omitted = fields[n:]
        data = render(omitted)
        try:
            units = counter(data) if counter is not None else len(data.encode("utf-8"))
        except Exception:
            raise blocked("TOKEN_COUNT_FAILED") from None
        if type(units) is not int or units < 1:
            raise blocked("TOKEN_COUNT_FAILED")
        if units <= limit:
            return Window(data, units, omitted)
    return Window(None, 0, fields)
