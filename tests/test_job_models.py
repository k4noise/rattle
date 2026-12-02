import json
import socket
from base64 import b64decode
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from rattle.http_models import (
    AvailabilityResult,
    HTTPResponseData,
    SendError,
    SendResult,
    SerializedRequest,
)
from rattle.job_models import (
    CrashList,
    CrashView,
    JobCreate,
    JobOptions,
    JobProgress,
    MinimizationView,
    RequestView,
    SendResultView,
)
from rattle.openapi import OpenAPIParser
from rattle.requests import MutationCase, RequestData

SPEC = "openapi: 3.0.3\npaths: {/items: {get: {}}}"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Job input validation must not perform network I/O")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


def test_job_input_validation_preserves_raw_spec_and_has_bounded_defaults() -> None:
    spec = '{"openapi":"3.0.3","paths":{},"paths":{}}'
    data = JobCreate(
        spec=spec,
        base_url="http://127.0.0.1:8000/api",
        availability_url="http://127.0.0.1:8000/ready",
    )
    assert data.spec == spec  # Дубликаты остаются видны парсеру.
    assert data.options.max_cases == 100 and data.options.max_crashes == 10
    assert data.options.max_request_bytes == 65_536
    assert data.options.max_response_bytes == 4096
    with pytest.raises(ValidationError):
        data.base_url = "http://other.test"


@pytest.mark.parametrize(
    "options",
    [
        {"max_cases": 0},
        {"max_cases": True},
        {"max_cases": 1.5},
        {"max_cases": "2"},
        {"max_cases": 1001},
        {"max_crashes": 21},
        {"max_minimization_checks": 101},
        {"max_unavailable": 0},
        {"timeout": float("nan")},
        {"timeout": float("inf")},
        {"timeout": True},
        {"timeout": 31},
        {"availability_timeout": 0},
        {"max_request_bytes": 262145},
        {"max_response_bytes": 16385},
        {"minimize": "false"},
        {"unknown": 1},
    ],
)
def test_invalid_job_options_are_not_silently_coerced(options: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        JobOptions.model_validate(options)


@pytest.mark.parametrize(
    "changes",
    [
        {"spec": {}},
        {"spec": ""},
        {"spec": "   "},
        {"spec": "\ud800"},
        {"spec": "я" * 600000},
        {"spec": "x" * 1048577},
        {"base_url": "file:///etc/passwd"},
        {"base_url": "http://user:secret@api.test"},
        {"base_url": "http://api.test/path?x=1"},
        {"base_url": "http://api.test/../x"},
        {"availability_url": "http://other.test/ready"},
        {"availability_url": "https://api.test/ready"},
        {"availability_url": "http://api.test:81/ready"},
        {"extra": 1},
    ],
)
def test_invalid_submission_data(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        JobCreate.model_validate({"spec": SPEC, "base_url": "http://api.test", **changes})


def test_sender_views_use_base64_not_lossy_utf8_and_keep_error_eof_and_availability() -> None:
    case = MutationCase(
        RequestData("POST", "/items", body={"x": 1}, has_body=True), "wrong_type", "body", ("x",)
    )
    result = SendResult(
        case,
        "crash",
        SerializedRequest(
            "POST", "http://api.test/items", (("X-A", "1"), ("X-A", "2")), b"\x00\xff"
        ),
        HTTPResponseData(200, content=b"\x80abc", complete=False, peer_eof=True),
        SendError("protocol", "eof"),
        AvailabilityResult("http://api.test/ready", True, 404),
    )
    view = SendResultView.from_result(result)
    assert view.request is not None and b64decode(view.request.content_base64 or "") == b"\x00\xff"
    assert view.request.headers == (("X-A", "1"), ("X-A", "2"))
    assert view.response is not None and b64decode(view.response.content_base64) == b"\x80abc"
    assert not view.response.complete and view.response.peer_eof
    assert view.error is not None and view.error.kind == "protocol"
    assert view.availability is not None and view.availability.status_code == 404
    assert SendResultView.model_validate_json(view.model_dump_json()) == view
    assert isinstance(case.request.body, dict)
    case.request.body["x"] = 99
    assert view.mutation.path == ("x",) and view.request.content_base64 == "AP8="
    long_error = SendResultView.from_result(
        replace(result, error=SendError("protocol", "x" * 5000))
    )
    assert long_error.error is not None and long_error.error.message_truncated
    assert len(long_error.error.message) == 4096


def test_absent_null_and_empty_bytes_remain_distinct_in_json() -> None:
    original = SerializedRequest("POST", "http://api.test/")
    views = [
        RequestView.from_request(replace(original, content=body)) for body in (None, b"null", b"")
    ]
    assert [view.content_base64 for view in views] == [None, "bnVsbA==", ""]


def test_readme_payload_and_swagger_example_are_the_same_valid_job() -> None:
    example = json.loads((Path(__file__).resolve().parents[1] / "examples/job.json").read_text())
    assert JobCreate.model_json_schema()["examples"][0] == example
    job = JobCreate.model_validate(example)
    assert len(OpenAPIParser().parse(job.spec).endpoints) == 1
    assert job.availability_url is None  # Без догадок об адресе health/probe.


def test_group_views_have_explicit_occurrence_semantics_and_json_roundtrip() -> None:
    original = SendResultView.from_result(
        SendResult(
            MutationCase(RequestData("GET", "/items"), "wrong_type", "query", ("q",)),
            "crash",
            SerializedRequest("GET", "http://api.test/items"),
            HTTPResponseData(500),
        )
    )
    group = CrashView(
        id=1,
        original=original,
        minimization=MinimizationView(state="skipped", stop_reason="disabled"),
    )
    assert group.occurrences == 1
    repeated = group.model_copy(update={"occurrences": 7})
    data = CrashList(job_id="job", total=1, crashes=(repeated,))
    assert CrashList.model_validate_json(data.model_dump_json()) == data
    assert data.total == 1 and data.crashes[0].occurrences == 7
    progress = JobProgress(endpoints_total=1, crashes=7, crash_groups=1)
    assert progress.crashes == 7 and progress.crash_groups == 1
    assert JobProgress(endpoints_total=0).crash_groups == 0
    with pytest.raises(ValidationError):
        CrashView.model_validate({**group.model_dump(), "occurrences": 0})
