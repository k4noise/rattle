from dataclasses import FrozenInstanceError, replace

import pytest

from rattle.crash_grouping import CrashKey, crash_key
from rattle.http_models import (
    AvailabilityResult,
    ErrorKind,
    HTTPResponseData,
    SendError,
    SendResult,
    SerializedRequest,
)
from rattle.minimization_models import CrashSignature
from rattle.models import HttpMethod
from rattle.requests import MutationCase, RequestData


def result(
    url: str = "http://api.test/items", *, status: int = 500, method: HttpMethod = "GET"
) -> SendResult:
    case = MutationCase(RequestData("POST", "/template/{id}"), "wrong_type", "query", ("q",))
    return SendResult(case, "crash", SerializedRequest(method, url), HTTPResponseData(status))


def interrupted(kind: ErrorKind = "response", status: int = 200) -> SendResult:
    return replace(
        result(status=status),
        response=HTTPResponseData(
            status, content=b"part", complete=False, peer_eof=kind == "protocol"
        ),
        error=SendError(kind, "body interrupted"),
        availability=AvailabilityResult("http://api.test/ready", True, 404),
    )


def test_key_fields() -> None:
    original = result("http://api.test:80/items/a%2Fb?q=1")
    expected = CrashKey(
        "GET", ("http", "api.test", 80), "/items/a%2Fb", CrashSignature("http_status", 500)
    )
    key = crash_key(original)
    assert key == expected and hash(key) == hash(expected)
    assert {key, expected} == {expected}
    with pytest.raises(FrozenInstanceError):
        expected.path = "/other"  # type: ignore[misc]


@pytest.mark.parametrize("query", ["", "?", "?q=2", "?other=3&q=4", "?q=a%3Fb%26c"])
def test_ignored_parts(query: str) -> None:
    changed = replace(
        result("http://api.test/items" + query),
        case=MutationCase(
            RequestData("PATCH", "/different", body={"x": [1]}, has_body=True),
            "missing_required",
            "body",
            ("x",),
        ),
        request=SerializedRequest("GET", "http://api.test/items" + query, (("X-A", "2"),), b"x"),
        response=HTTPResponseData(500, (("X-Error", "different"),), b"different body"),
    )
    assert crash_key(changed) == crash_key(result())


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("http://API.TEST:80/items", "http://api.test/items"),
        ("https://api.test:443/items", "https://api.test/items"),
        ("http://[::1]:80/items", "http://[::1]/items"),
        ("http://api.test", "http://api.test/"),
    ],
)
def test_origin_normalization(left: str, right: str) -> None:
    assert crash_key(result(left)) == crash_key(result(right))


@pytest.mark.parametrize(
    "url",
    [
        "https://api.test/items",
        "http://other.test/items",
        "http://api.test:81/items",
        "http://api.test/Items",
        "http://api.test/items/",
        "http://api.test/items/broken",
        "http://api.test/items%2F",
        "http://api.test/items%3Fq=1",
    ],
)
def test_different_targets(url: str) -> None:
    assert crash_key(result(url)) != crash_key(result())


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("/items/a%2Fb", "/items/a/b"),
        ("/items/%7Euser", "/items/~user"),
        ("/items/a%2fb", "/items/a%2Fb"),
        ("/items/a%3Fb", "/items/a?b"),
        ("/items/%252F", "/items/%2F"),
    ],
)
def test_escapes_not_decoded(left: str, right: str) -> None:
    assert crash_key(result("http://api.test" + left)) != crash_key(
        result("http://api.test" + right)
    )


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_different_methods(method: HttpMethod) -> None:
    assert crash_key(result(method=method)) != crash_key(result())


def test_signature_in_key() -> None:
    read, eof = crash_key(interrupted()), crash_key(interrupted("protocol"))
    assert read is not None and read.signature == CrashSignature("read_error", 200)
    assert eof is not None and eof.signature == CrashSignature("peer_eof", 200)
    assert len({crash_key(result()), crash_key(result(status=503)), read, eof}) == 4
    assert crash_key(result(status=400)) is None
    assert crash_key(replace(interrupted(), availability=None)) is None


@pytest.mark.parametrize(
    "url",
    [
        "/items",
        "file:///items",
        "http:///items",
        "http://[invalid]/items",
        "http://api.test:bad/items",
        "http://api.test:0/items",
        "http://api.test:65536/items",
        "http://user:secret@api.test/items",
        "http://api.test/items#fragment",
    ],
)
def test_invalid_url_has_no_key(url: str) -> None:
    assert crash_key(result(url)) is None
