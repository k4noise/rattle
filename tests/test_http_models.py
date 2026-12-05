import pytest

from rattle.exceptions import (
    RequestSendingError,
    RequestSerializationError,
    SenderStateError,
    TargetUnavailableError,
    UnsendableRequestError,
)
from rattle.http_models import HTTPResponseData, SendError, SendResult, SerializedRequest
from rattle.requests import MutationCase, RequestData


def test_absent_and_null_body() -> None:
    absent = SerializedRequest("POST", "https://api.example.test/items")
    null = SerializedRequest("POST", "https://api.example.test/items", content=b"null")
    assert absent.content is None and null.content == b"null"
    assert absent != null


def test_partial_response() -> None:
    case = MutationCase(RequestData("GET", "/"), "missing_required", "query", ("q",))
    response = HTTPResponseData(200, content=b"partial", complete=False)
    result = SendResult(
        case, "network_error", response=response, error=SendError("response", "interrupted")
    )
    assert result.is_crash is False
    assert result.response is not None and result.response.complete is False
    assert result.error is not None and result.error.kind == "response"
    error = TargetUnavailableError(result, 3)
    assert error.last_result is result
    assert error.consecutive_failures == 3


@pytest.mark.parametrize(
    "error", [RequestSerializationError, UnsendableRequestError, SenderStateError]
)
def test_common_exception(error: type[RequestSendingError]) -> None:
    with pytest.raises(RequestSendingError):
        raise error("reason")
