"""Report optional Python dependency failures at the selected capability boundary."""

from collections.abc import Iterator
from contextlib import contextmanager

from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure


@contextmanager
def require_extra(extra: str) -> Iterator[None]:
    """Wrap imports only. Runtime or configuration failures have their own diagnostics."""
    try:
        yield
    except (ImportError, OSError):
        raise RuntimeFailure(
            ExitCode.ENVIRONMENT_UNAVAILABLE,
            "OPTIONAL_DEPENDENCY_UNAVAILABLE",
            f"Could not load the Python dependencies for agentqit[{extra}]",
            source="dependencies",
            details={"extra": extra},
            hint=f"Install agentqit[{extra}] at the same version in this environment and restart the host.",
            execution_outcome="not_sent",
            retry_advice="do_not_retry",
        ) from None
