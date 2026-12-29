from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from qa_runtime.handlers.http import HttpOperationHandler
from qa_runtime.models import ExecutionContext, HttpRequest, HttpResult, HttpServiceConfig
from qa_runtime.ports.auth import AuthContext


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("retry", "mutating", "key", "calls"),
    [
        (None, False, False, 2),
        (True, True, False, 1),
        (True, True, True, 2),
        (False, False, False, 1),
        (False, True, True, 1),
    ],
)
async def test_unauthorized_attempts(retry, mutating, key, calls):
    service = HttpServiceConfig(
        baseUrl="https://dome.invalid", authRef="desk", **({"retryUnauthorized": retry} if retry is not None else {})
    )
    request = HttpRequest(
        method="POST" if mutating else "GET", url=service.base_url, headers={"Idempotency-Key": "a"} if key else {}
    )
    port, provider = AsyncMock(), AsyncMock()
    provider.authorize.return_value = request
    port.send.side_effect = [HttpResult(status_code=401), HttpResult(status_code=200)]
    handler = HttpOperationHandler(port, auth_providers={"desk": provider})
    context = AuthContext(
        execution=ExecutionContext(run_id="run", environment="qa", trace_id="id", traceparent="tp"),
        operation_id="dome",
        service="dome",
        params={},
        mutating=mutating,
    )
    result = await handler._send(request, context, service.auth_ref, retry_unauthorized=service.retry_unauthorized)
    assert port.send.await_count == provider.authorize.await_count == calls
    assert result.status_code == (401 if calls == 1 else 200)
    provider.invalidate.assert_awaited_once()


def test_single_attempt_is_a_strict_boolean():
    with pytest.raises(ValidationError):
        HttpServiceConfig(baseUrl="https://dome.invalid", retryUnauthorized="no")
