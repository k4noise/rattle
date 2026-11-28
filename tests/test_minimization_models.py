from dataclasses import FrozenInstanceError, replace

import pytest

from rattle.exceptions import (
    InvalidCrashError,
    MinimizationLimitError,
    RattleError,
    RequestMinimizationError,
)
from rattle.http_models import (
    AvailabilityResult,
    HTTPResponseData,
    SendError,
    SendResult,
    SerializedRequest,
)
from rattle.minimization_models import (
    CrashSignature,
    MinimizationResult,
    MinimizationStep,
    crash_signature,
)
from rattle.requests import MutationCase, RequestData


def _result(status: int = 500) -> SendResult:
    case = MutationCase(RequestData("GET", "/items"), "wrong_type", "query", ("q",))
    return SendResult(
        case,
        "crash",
        SerializedRequest("GET", "http://api.example.test/items"),
        HTTPResponseData(status),
    )


def _interrupted(*, eof: bool = False) -> SendResult:
    return replace(
        _result(200),
        response=HTTPResponseData(200, content=b"abc", complete=False, peer_eof=eof),
        error=SendError("protocol" if eof else "response", "interrupted"),
        availability=AvailabilityResult("http://api.example.test/ready", True, 200),
    )


@pytest.mark.parametrize("status", [500, 501, 503, 599])
def test_status_signature_is_exact_and_has_precedence_over_body_error(status: int) -> None:
    signature = CrashSignature("http_status", status)
    assert crash_signature(_result(status)) == signature
    assert (
        crash_signature(
            replace(
                _interrupted(eof=True),
                response=HTTPResponseData(status, complete=False, peer_eof=True),
                availability=None,
            )
        )
        == signature
    )


@pytest.mark.parametrize("status", [199, 200, 301, 400, 499, 600])
def test_status_outside_5xx_does_not_suffice_even_with_crash_outcome(status: int) -> None:
    assert crash_signature(_result(status)) is None


@pytest.mark.parametrize("eof", [False, True])
def test_interruption_preserves_error_kind_and_response_status(eof: bool) -> None:
    assert crash_signature(_interrupted(eof=eof)) == CrashSignature(
        "peer_eof" if eof else "read_error", 200
    )
    assert crash_signature(_interrupted(eof=False)) != crash_signature(_interrupted(eof=True))
    assert crash_signature(_interrupted(eof=eof)) != crash_signature(
        replace(
            _interrupted(eof=eof),
            response=HTTPResponseData(201, complete=False, peer_eof=eof),
        )
    )


@pytest.mark.parametrize(
    "result",
    [
        replace(_result(), outcome="network_error"),
        replace(_result(), request=None),
        replace(_result(), response=None),
        replace(_interrupted(), availability=None),
        replace(_interrupted(), availability=AvailabilityResult("http://api.example.test", False)),
        replace(_interrupted(), error=None),
        replace(_interrupted(), error=SendError("timeout", "timeout")),
        replace(_interrupted(), error=SendError("protocol", "no EOF evidence")),
        replace(_interrupted(), response=HTTPResponseData(200)),
        replace(_interrupted(), response=HTTPResponseData(200, complete=False, truncated=True)),
        replace(_interrupted(eof=True), outcome="network_error"),
    ],
)
def test_ambiguous_or_incomplete_evidence_is_not_promoted_to_a_crash(result: SendResult) -> None:
    assert crash_signature(result) is None


def test_result_properties_distinguish_recheck_reduction_and_unconfirmed_original() -> None:
    initial = _result()
    signature = CrashSignature("http_status", 500)
    recheck = MinimizationStep("recheck", initial, True)
    reduced = MinimizationStep("remove_body", initial, True, "body")
    rejected = MinimizationStep("remove_parameters", initial, False)
    result = MinimizationResult(initial, signature, None, (), "not_reproduced")
    assert not result.reproduced and not result.reduced and result.checks == 0
    result = replace(result, best=initial, steps=(recheck, rejected), stop_reason="check_limit")
    assert result.reproduced and not result.reduced and result.checks == 2
    result = replace(result, steps=(recheck, reduced))
    assert result.reduced
    with pytest.raises(FrozenInstanceError):
        result.best = None  # type: ignore[misc]


@pytest.mark.parametrize("error_type", [InvalidCrashError, MinimizationLimitError])
def test_minimization_errors_have_a_common_base(error_type: type[RequestMinimizationError]) -> None:
    assert issubclass(error_type, RattleError)
    with pytest.raises(RequestMinimizationError):
        raise error_type("reason")
