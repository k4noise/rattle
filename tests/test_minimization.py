import socket
from collections.abc import Callable
from dataclasses import replace
from typing import cast

import pytest

from rattle._reductions import request_key
from rattle.exceptions import (
    InvalidCrashError,
    MinimizationLimitError,
    RequestMinimizationError,
    RequestSerializationError,
    TargetUnavailableError,
    UnsendableRequestError,
)
from rattle.http_models import (
    AvailabilityResult,
    HTTPResponseData,
    SendError,
    SendResult,
)
from rattle.minimization import RequestMinimizer
from rattle.minimization_models import crash_signature
from rattle.requests import JSONValue, MutationCase, RequestData, RequestParameter
from rattle.serialization import RequestSerializer

BASE = "https://api.example.test/api"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Minimization unit tests must not connect to a socket")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


def _case(data: RequestData | None = None) -> MutationCase:
    return MutationCase(
        data
        or RequestData("POST", "/items", body={"boom": "BOOM", "noise": [1, 2]}, has_body=True),
        "wrong_type",
        "body",
        ("boom",),
    )


def _response(case: MutationCase, status: int = 500) -> SendResult:
    try:
        wire = RequestSerializer(BASE).serialize(case.request)
    except UnsendableRequestError as error:
        return SendResult(case, "unsendable", error=SendError("unsendable", str(error)))
    except RequestSerializationError as error:
        return SendResult(case, "serialization_error", error=SendError("serialization", str(error)))
    return SendResult(
        case, "crash" if 500 <= status <= 599 else "response", wire, HTTPResponseData(status)
    )


def _checker(predicate: Callable[[RequestData], bool]) -> Callable[[MutationCase], SendResult]:
    return lambda case: _response(case, 500 if predicate(case.request) else 200)


def _interrupted(case: MutationCase, *, eof: bool = False, status: int = 200) -> SendResult:
    return replace(
        _response(case),
        response=HTTPResponseData(status, content=b"abc", complete=False, peer_eof=eof),
        error=SendError("protocol" if eof else "response", "body interrupted"),
        availability=AvailabilityResult("https://api.example.test/ready", True, 200),
    )


@pytest.mark.parametrize("status", [200, 400, 503])
def test_initial_request_is_rechecked_once_before_any_reduction(status: int) -> None:
    initial = _response(_case())
    calls: list[MutationCase] = []

    def send(case: MutationCase) -> SendResult:
        calls.append(case)
        return _response(case, status)

    result = RequestMinimizer().minimize(initial, send)
    assert result.stop_reason == "not_reproduced" and result.best is None
    assert not result.reproduced and not result.reduced and result.checks == 1
    assert len(calls) == 1 and request_key(calls[0].request) == request_key(initial.case.request)
    assert result.steps[0].operation == "recheck" and not result.steps[0].accepted


@pytest.mark.parametrize(
    "initial",
    [
        _response(_case(), 200),
        replace(_response(_case()), request=None),
        replace(_interrupted(_case(), eof=True), availability=None),
        replace(_interrupted(_case()), error=SendError("protocol", "no observed EOF")),
    ],
)
def test_invalid_initial_crashes_are_rejected_without_calling_send(initial: SendResult) -> None:
    def forbidden(case: MutationCase) -> SendResult:
        raise AssertionError("Invalid initial result must not be replayed")

    with pytest.raises(InvalidCrashError):
        RequestMinimizer().minimize(initial, forbidden)


def test_mutated_original_case_is_not_mistaken_for_replaying_its_wire_snapshot() -> None:
    body: dict[str, JSONValue] = {"value": "old"}
    initial = _response(_case(RequestData("POST", "/items", body=body, has_body=True)))
    body["value"] = "new"
    result = RequestMinimizer().minimize(initial, _response)
    assert result.stop_reason == "not_reproduced" and result.best is None
    assert result.steps[0].result.request != result.original.request
    assert result.original.request is not None and b"old" in cast(
        bytes, result.original.request.content
    )


@pytest.mark.parametrize("field", ["url", "headers", "content", "method"])
def test_recheck_requires_the_same_prepared_http_request(field: str) -> None:
    initial = _response(_case())
    assert initial.request is not None

    def changed(case: MutationCase) -> SendResult:
        result = _response(case)
        assert result.request is not None
        wire = result.request
        changes = {
            "url": replace(wire, url=BASE + "/other"),
            "headers": replace(wire, headers=(("X-Other", "1"),)),
            "content": replace(wire, content=b"null"),
            "method": replace(wire, method="PUT"),
        }
        return replace(result, request=changes[field])

    result = RequestMinimizer().minimize(initial, changed)
    assert result.stop_reason == "not_reproduced" and result.checks == 1


def test_nested_body_is_reduced_to_the_trigger_with_source_mutation_metadata_intact() -> None:
    data = RequestData(
        "POST",
        "/items",
        (RequestParameter("noise", "query", "value", "form", True),),
        {
            "noise": [1, 2],
            "rows": [{"unused": True}, {"trigger": "prefixBOOMsuffix", "extra": 123}],
        },
        True,
        "application/json",
    )
    case = MutationCase(data, "wrong_type", "body", ("rows", 1, "trigger"))

    def triggered(request: RequestData) -> bool:
        body = request.body
        if not request.has_body or not isinstance(body, dict):
            return False
        rows = body.get("rows")
        return isinstance(rows, list) and any(
            isinstance(row, dict)
            and isinstance(row.get("trigger"), str)
            and "BOOM" in cast(str, row["trigger"])
            for row in rows
        )

    initial = _response(case)
    result = RequestMinimizer(max_checks=200).minimize(initial, _checker(triggered))
    assert result.stop_reason == "completed" and result.reduced and result.reproduced
    assert result.best is not None
    assert result.best.case.request.body == {"rows": [{"trigger": "BOOM"}]}
    assert result.best.case.request.parameters == ()
    assert result.best.case.path == (
        "rows",
        1,
        "trigger",
    )  # Это исходная мутация, не текущий индекс.
    assert any(step.path == ("rows", 0, "trigger") for step in result.steps)
    assert initial.case.request == data and len(cast(dict[str, JSONValue], data.body)) == 2
    keys = [request_key(step.result.case.request) for step in result.steps]
    assert len(keys) == len(set(keys))
    assert all(
        crash_signature(step.result) == result.signature for step in result.steps if step.accepted
    )


def test_another_5xx_is_rejected_instead_of_being_accepted_as_the_same_crash() -> None:
    initial = _response(_case())
    key = request_key(initial.case.request)
    result = RequestMinimizer().minimize(
        initial, lambda case: _response(case, 500 if request_key(case.request) == key else 503)
    )
    assert result.stop_reason == "completed" and not result.reduced
    assert result.best is not None and result.best.case == initial.case
    assert result.steps[0].accepted
    assert all(not step.accepted for step in result.steps[1:])


@pytest.mark.parametrize("eof", [False, True])
def test_interruption_cannot_change_kind_or_become_a_5xx(eof: bool) -> None:
    initial = _interrupted(_case(), eof=eof)
    key = request_key(initial.case.request)
    calls = 0

    def send(case: MutationCase) -> SendResult:
        nonlocal calls
        calls += 1
        if request_key(case.request) == key:
            return _interrupted(case, eof=eof)
        return _interrupted(case, eof=not eof) if calls % 2 else _response(case, 500)

    result = RequestMinimizer().minimize(initial, send)
    assert result.stop_reason == "completed" and not result.reduced
    assert result.best is not None and crash_signature(result.best) == result.signature


def test_interruption_status_must_also_match() -> None:
    initial = _interrupted(_case(), eof=True)
    key = request_key(initial.case.request)
    result = RequestMinimizer().minimize(
        initial,
        lambda case: _interrupted(
            case, eof=True, status=200 if request_key(case.request) == key else 201
        ),
    )
    assert result.stop_reason == "completed" and not result.reduced


def test_group_deletion_can_remove_parameters_that_cannot_be_removed_individually() -> None:
    data = RequestData(
        "GET",
        "/items",
        (
            RequestParameter("a", "query", 1, "form", True),
            RequestParameter("b", "query", 1, "form", True),
        ),
    )
    initial = _response(_case(data))
    result = RequestMinimizer().minimize(
        initial, _checker(lambda request: len(request.parameters) in {0, 2})
    )
    assert result.best is not None and result.best.case.request.parameters == ()
    assert result.stop_reason == "completed" and result.checks == 2


def test_path_parameters_are_unchanged_while_other_values_shrink_with_their_settings() -> None:
    parameters = (
        RequestParameter("id", "path", "long", "simple", False),
        RequestParameter("q", "query", ["a", "b"], "form", True, True),
        RequestParameter("X-Flag", "header", "text", "simple", True),
        RequestParameter("session", "cookie", "text", "form", False),
    )
    initial = _response(_case(RequestData("GET", "/items/{id}", parameters)))
    result = RequestMinimizer(max_checks=200).minimize(
        initial, _checker(lambda request: len(request.parameters) == 4)
    )
    assert result.stop_reason == "completed" and result.best is not None
    best = result.best.case.request
    assert best.method == "GET" and best.path == "/items/{id}"
    assert best.parameters[0] == parameters[0]
    for reduced, original in zip(best.parameters, parameters, strict=True):
        assert replace(reduced, value=original.value) == original
    assert any(step.result.outcome == "unsendable" for step in result.steps)
    assert all(step.result.case.request.parameters[0] == parameters[0] for step in result.steps)


@pytest.mark.parametrize("path", ["/other", "/items/", "/%69tems", "/items%2F", "/ITEMS"])
def test_a_different_encoded_url_path_is_rejected_despite_matching_origin_and_status(
    path: str,
) -> None:
    initial = _response(_case())
    calls = 0

    def send(case: MutationCase) -> SendResult:
        nonlocal calls
        calls += 1
        result = _response(case)
        assert result.request is not None
        if calls > 1:
            result = replace(result, request=replace(result.request, url=BASE + path))
        return result

    result = RequestMinimizer().minimize(initial, send)
    assert result.stop_reason == "completed" and not result.reduced
    assert result.best is not None and result.best.request == initial.request
    assert len(result.steps) > 1 and all(not step.accepted for step in result.steps[1:])


def test_absent_body_and_explicit_null_are_checked_as_distinct_requests() -> None:
    initial = _response(_case(RequestData("POST", "/items", has_body=True)))
    result = RequestMinimizer().minimize(initial, _checker(lambda data: data.has_body))
    assert result.stop_reason == "completed" and result.checks == 2
    assert result.best is not None and result.best.request is not None
    assert result.best.request.content == b"null" and not result.reduced
    assert result.steps[1].result.request is not None
    assert result.steps[1].result.request.content is None and not result.steps[1].accepted


@pytest.mark.parametrize("value", [100, -100, 1.5, True])
def test_scalars_are_simplified_without_type_coercion(value: int | float | bool) -> None:
    initial = _response(_case(RequestData("POST", "/items", body=value, has_body=True)))
    result = RequestMinimizer().minimize(initial, _checker(lambda data: data.has_body))
    assert result.best is not None and result.best.case.request.body == 0
    assert type(result.best.case.request.body) is type(value)
    assert result.stop_reason == "completed" and result.reduced


def test_integer_reduction_can_reach_a_nonzero_boundary() -> None:
    initial = _response(_case(RequestData("POST", "/items", body=1000, has_body=True)))
    result = RequestMinimizer(max_checks=200).minimize(
        initial,
        _checker(lambda data: data.has_body and isinstance(data.body, int) and data.body >= 10),
    )
    assert result.best is not None and result.best.case.request.body == 10
    assert result.stop_reason == "completed"


def test_check_limit_includes_recheck_and_rejected_results_and_resets_per_call() -> None:
    minimizer = RequestMinimizer(max_checks=2)
    calls: list[MutationCase] = []
    initial = _response(_case())

    def send(case: MutationCase) -> SendResult:
        calls.append(case)
        return _response(case, 500 if case.request.has_body else 200)

    for _ in range(2):
        result = minimizer.minimize(initial, send)
        assert result.stop_reason == "check_limit" and result.checks == 2
        assert result.best is not None and not result.reduced
    assert len(calls) == 4


@pytest.mark.parametrize("has_body", [False, True])
def test_single_check_can_finish_only_when_no_reduction_exists(has_body: bool) -> None:
    initial = _response(_case(RequestData("POST", "/items", has_body=has_body)))
    result = RequestMinimizer(max_checks=1).minimize(initial, _response)
    assert result.stop_reason == ("check_limit" if has_body else "completed")
    assert result.checks == 1 and result.reproduced


def test_candidate_limit_bounds_duplicate_generation_without_rechecking_duplicates() -> None:
    initial = _response(_case(RequestData("POST", "/items", body=[None] * 64, has_body=True)))
    key = request_key(initial.case.request)
    result = RequestMinimizer(max_candidates=10).minimize(
        initial, lambda case: _response(case, 500 if request_key(case.request) == key else 200)
    )
    assert result.stop_reason == "candidate_limit" and result.reproduced
    assert 1 < result.checks < 11
    keys = [request_key(step.result.case.request) for step in result.steps]
    assert len(keys) == len(set(keys))


@pytest.mark.parametrize("fail_on", [1, 3])
def test_target_unavailability_keeps_the_best_and_final_failed_attempt(fail_on: int) -> None:
    initial = _response(
        _case(
            RequestData(
                "POST",
                "/items",
                (RequestParameter("noise", "query", 1, "form", True),),
                {"boom": 1},
                True,
            )
        )
    )
    calls = 0

    def send(case: MutationCase) -> SendResult:
        nonlocal calls
        calls += 1
        if calls == fail_on:
            failed = replace(
                _response(case),
                outcome="network_error",
                response=None,
                error=SendError("connection", "offline"),
            )
            raise TargetUnavailableError(failed, 3)
        assert calls < fail_on
        return _response(case)

    result = RequestMinimizer().minimize(initial, send)
    assert result.stop_reason == "target_unavailable" and calls == fail_on
    assert result.checks == fail_on and not result.steps[-1].accepted
    assert result.steps[-1].result.outcome == "network_error"
    assert result.reproduced is (fail_on > 1)
    if fail_on > 1:
        assert result.best is not None and result.best.case.request.parameters == ()
        assert result.best.case.request.has_body


def test_network_error_without_sender_abort_is_rejected_not_promoted_to_a_crash() -> None:
    initial = _response(_case())
    key = request_key(initial.case.request)

    def send(case: MutationCase) -> SendResult:
        response = _response(case)
        return (
            response
            if request_key(case.request) == key
            else replace(
                response,
                outcome="network_error",
                error=SendError("timeout", "timeout"),
                availability=AvailabilityResult("https://api.example.test/ready", True, 200),
            )
        )

    result = RequestMinimizer().minimize(initial, send)
    assert result.stop_reason == "completed" and not result.reduced


def test_programming_errors_in_send_are_not_swallowed() -> None:
    def send(case: MutationCase) -> SendResult:
        raise RuntimeError("bug in checker")

    with pytest.raises(RuntimeError, match="bug in checker"):
        RequestMinimizer().minimize(_response(_case()), send)


@pytest.mark.parametrize("mutate_argument", [False, True])
def test_checker_cannot_mutate_input_or_substitute_another_case(mutate_argument: bool) -> None:
    initial = _response(_case())
    before = request_key(initial.case.request)

    def bad_send(case: MutationCase) -> SendResult:
        if mutate_argument:
            result = _response(case)
            assert isinstance(case.request.body, dict)
            case.request.body["changed"] = True
            return result
        return _response(replace(case, request=RequestData("GET", "/other")))

    with pytest.raises(RequestMinimizationError, match="другого case"):
        RequestMinimizer().minimize(initial, bad_send)
    assert before == request_key(initial.case.request)


def test_original_best_history_and_callback_arguments_have_independent_json() -> None:
    initial = _response(_case())
    arguments: list[MutationCase] = []

    def send(case: MutationCase) -> SendResult:
        arguments.append(case)
        return _response(case, 500 if case.request.has_body else 200)

    result = RequestMinimizer().minimize(initial, send)
    assert result.best is not None and result.best.case.request.body == {}
    assert isinstance(initial.case.request.body, dict)
    initial.case.request.body["source"] = True
    for argument in arguments:
        if isinstance(argument.request.body, dict):
            argument.request.body["callback"] = True
    snapshots = [result.original, result.best, *(step.result for step in result.steps)]
    for snapshot in snapshots:
        if isinstance(snapshot.case.request.body, dict):
            assert "source" not in snapshot.case.request.body
            assert "callback" not in snapshot.case.request.body
    history_body = result.steps[0].result.case.request.body
    assert isinstance(history_body, dict)
    history_body["history"] = True
    assert isinstance(result.original.case.request.body, dict)
    assert "history" not in result.original.case.request.body
    assert "history" not in result.best.case.request.body
    result.best.case.request.body["best"] = True
    assert "best" not in result.steps[-1].result.case.request.body  # type: ignore[operator]


@pytest.mark.parametrize("kwargs", [{"max_nodes": 1}, {"max_depth": 0}, {"max_data_bytes": 8}])
def test_input_budgets_fail_before_any_send(kwargs: dict[str, int]) -> None:
    def forbidden(case: MutationCase) -> SendResult:
        raise AssertionError("Over-budget input must not reach send")

    with pytest.raises(MinimizationLimitError):
        RequestMinimizer(**kwargs).minimize(_response(_case()), forbidden)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_checks": 0},
        {"max_checks": True},
        {"max_checks": 1.5},
        {"max_candidates": 0},
        {"max_candidates": -1},
        {"max_candidates": False},
    ],
)
def test_invalid_search_limits(kwargs: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        RequestMinimizer(**kwargs)


def test_a_different_target_is_never_accepted_after_a_successful_recheck() -> None:
    initial = _response(_case())
    calls = 0

    def send(case: MutationCase) -> SendResult:
        nonlocal calls
        calls += 1
        response = _response(case)
        assert response.request is not None
        if calls > 1:
            response = replace(
                response, request=replace(response.request, url="https://other.test/items")
            )
        return response

    result = RequestMinimizer().minimize(initial, send)
    assert result.stop_reason == "completed" and not result.reduced


@pytest.mark.parametrize("stop_after", [0, 1, 2, 3])
def test_cooperative_cancellation_keeps_best_without_another_http_check(stop_after: int) -> None:
    initial = _response(
        _case(
            RequestData(
                "POST", "/items", (RequestParameter("q", "query", 1, "form", True),), {"x": 1}, True
            )
        )
    )
    calls = 0

    def send(case: MutationCase) -> SendResult:
        nonlocal calls
        calls += 1
        return _response(case)

    result = RequestMinimizer().minimize(initial, send, should_stop=lambda: calls >= stop_after)
    assert result.stop_reason == "cancelled" and result.checks == stop_after and calls == stop_after
    assert result.reproduced is (stop_after > 0)
    if stop_after > 0:
        assert result.best is not None
        assert result.best.request == result.steps[-1].result.request
    if stop_after >= 2:
        assert result.best is not None and result.best.case.request.parameters == ()
    if stop_after == 3:
        assert result.best is not None and not result.best.case.request.has_body


def test_value_growth_at_the_input_budget_is_skipped_without_losing_best() -> None:
    initial = _response(_case(RequestData("POST", "/items", body=True, has_body=True)))
    result = RequestMinimizer(max_data_bytes=18).minimize(
        initial, _checker(lambda data: data.has_body)
    )
    assert result.stop_reason == "completed" and result.reproduced
    assert result.checks == 2 and result.best is not None and result.best.case.request.body is True
