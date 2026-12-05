from dataclasses import asdict

import pytest

from rattle.exceptions import (
    GenerationLimitError,
    NoExampleError,
    RequestGenerationError,
    UnsupportedSchemaError,
)
from rattle.requests import RequestData


def test_absent_and_null_body() -> None:
    absent = RequestData("POST", "/items")
    null = RequestData("POST", "/items", body=None, has_body=True, content_type="application/json")

    assert absent != null
    assert absent.has_body is False
    assert null.has_body is True
    assert asdict(null)["body"] is None


@pytest.mark.parametrize("error", [UnsupportedSchemaError, NoExampleError, GenerationLimitError])
def test_common_exception(error: type[RequestGenerationError]) -> None:
    with pytest.raises(RequestGenerationError):
        raise error("reason")
