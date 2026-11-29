import math
from dataclasses import replace
from typing import cast

import pytest

from rattle._reductions import ReductionLimits, _cuts, reductions, request_key, snapshot_case
from rattle.exceptions import MinimizationLimitError, RequestMinimizationError
from rattle.requests import (
    GenerationWarning,
    JSONValue,
    MutationCase,
    RequestData,
    RequestParameter,
)


def _case(data: RequestData) -> MutationCase:
    return MutationCase(data, "wrong_type", "body", ("original", 1))


def _body(value: JSONValue) -> RequestData:
    return RequestData("POST", "/items", body=value, has_body=True, content_type="application/json")


def test_snapshot_breaks_aliases_and_preserves_all_request_and_mutation_metadata() -> None:
    shared: dict[str, JSONValue] = {"items": [True, 1, 1.0, None]}
    parameter = RequestParameter("q", "query", shared, "form", False, True)
    warning = GenerationWarning("omitted_optional", "body", ("x",), "reason")
    case = _case(replace(_body(shared), parameters=(parameter,), warnings=(warning,)))
    copied = snapshot_case(case, ReductionLimits())
    assert copied == case and copied is not case and copied.request is not case.request
    assert copied.request.body is not shared
    assert copied.request.parameters[0].value is not shared
    assert copied.request.body is not copied.request.parameters[0].value
    assert copied.request.warnings == (warning,)
    assert copied.request.parameters[0].allow_reserved is True
    shared["items"] = []
    assert copied.request.body == {"items": [True, 1, 1.0, None]}
    copied.request.body["new"] = "value"
    assert "new" not in cast(dict[str, JSONValue], copied.request.parameters[0].value)


@pytest.mark.parametrize(
    "value", [float("inf"), float("-inf"), float("nan"), {1: "bad"}, {"bad": {1, 2}}, (1,)]
)
def test_non_json_values_are_explicit_errors(value: object) -> None:
    with pytest.raises(RequestMinimizationError):
        snapshot_case(_case(_body(cast(JSONValue, value))), ReductionLimits())


def test_cycles_are_rejected_but_repeated_sibling_objects_are_not_cycles() -> None:
    cyclic: list[JSONValue] = []
    cyclic.append(cyclic)
    with pytest.raises(RequestMinimizationError, match="Цикл"):
        snapshot_case(_case(_body(cyclic)), ReductionLimits())
    child: list[JSONValue] = [1]
    copied = snapshot_case(_case(_body([child, child])), ReductionLimits())
    result = cast(list[JSONValue], copied.request.body)
    assert result == [[1], [1]] and result[0] is not result[1]


@pytest.mark.parametrize(
    "limits",
    [
        ReductionLimits(max_depth=0),
        ReductionLimits(max_nodes=4),
        ReductionLimits(max_data_bytes=8),
    ],
)
def test_input_budgets_raise_minimization_limit_error(limits: ReductionLimits) -> None:
    with pytest.raises(MinimizationLimitError):
        snapshot_case(_case(_body({"nested": [1, 2, 3]})), limits)


def test_zero_depth_allows_scalars_and_byte_budget_counts_json_escapes() -> None:
    snapshot_case(_case(_body("a")), ReductionLimits(max_depth=0))
    with pytest.raises(MinimizationLimitError):
        snapshot_case(_case(_body("я" * 10)), ReductionLimits(max_data_bytes=64))


@pytest.mark.parametrize(
    "name,value",
    [
        ("max_nodes", 0),
        ("max_depth", -1),
        ("max_data_bytes", 0),
        ("max_nodes", True),
        ("max_depth", 1.5),
        ("max_data_bytes", math.inf),
    ],
)
def test_invalid_snapshot_limits(name: str, value: int) -> None:
    with pytest.raises(ValueError):
        ReductionLimits(**{name: value})


def test_absent_body_metadata_must_be_consistent() -> None:
    for data in (RequestData("POST", "/", body=1), RequestData("POST", "/", content_type="x")):
        with pytest.raises(RequestMinimizationError):
            snapshot_case(_case(data), ReductionLimits())


def test_request_key_preserves_json_types_absence_order_and_serialization_flags() -> None:
    values: list[JSONValue] = [True, 1, 1.0, "1", None, [], {}]
    keys = {request_key(_body(value)) for value in values}
    assert len(keys) == 7
    assert request_key(_body(None)) != request_key(RequestData("POST", "/items"))
    assert request_key(_body({"x": 1, "y": 2})) != request_key(_body({"y": 2, "x": 1}))
    parameter = RequestParameter("q", "query", "x", "form", True)
    data = replace(_body(None), parameters=(parameter,))
    assert request_key(data) != request_key(
        replace(data, parameters=(replace(parameter, allow_reserved=True),))
    )
    assert request_key(data) != request_key(
        replace(data, parameters=(replace(parameter, explode=False),))
    )


@pytest.mark.parametrize("length", [0, 1, 2, 3, 7, 16, 33])
def test_deletion_chunks_are_deterministic_and_include_every_single_item(length: int) -> None:
    cuts = list(_cuts(length))
    assert cuts == list(_cuts(length))
    assert len(cuts) == len(set(cuts))
    assert all(0 <= start < stop <= length for start, stop in cuts)
    assert all((i, i + 1) in cuts for i in range(length))
    if length:
        assert cuts[0] == (0, length) and len(cuts) == 2 * length - 1


def test_parameter_deletion_keeps_path_parameters_and_all_other_metadata() -> None:
    path = RequestParameter("id", "path", "item", "simple", False)
    query = RequestParameter("q", "query", "abc", "form", True, True)
    header = RequestParameter("X-Mode", "header", True, "simple", True)
    cookie = RequestParameter("session", "cookie", "abc", "form", False)
    data = replace(_body({"x": 1}), path="/items/{id}", parameters=(query, path, header, cookie))
    edits = list(reductions(data))
    assert edits[0].operation == "remove_parameters"
    assert edits[0].request.parameters == (path,)
    for edit in edits:
        assert edit.request.method == data.method and edit.request.path == data.path
        assert next(p for p in edit.request.parameters if p.location == "path") == path
        for parameter in edit.request.parameters:
            original = next(p for p in data.parameters if p.name == parameter.name)
            assert replace(parameter, value=original.value) == original
    assert data.parameters == (query, path, header, cookie)
    body_removal = next(edit for edit in edits if edit.operation == "remove_body")
    assert not body_removal.request.has_body and body_removal.request.body is None
    assert body_removal.request.content_type is None


@pytest.mark.parametrize(
    "value", ["broken", True, 42, 1.25, ["broken", "extra"], {"id": "broken", "noise": 100}]
)
def test_path_values_are_not_reduced_even_when_they_are_collections(value: JSONValue) -> None:
    parameter = RequestParameter("id", "path", value, "simple", False)
    data = RequestData("GET", "/items/{id}", (parameter,))
    assert list(reductions(data)) == []


def test_nested_reductions_report_value_path_without_changing_the_source() -> None:
    data = _body({"outer": ["abc", {"x": 10, "y": True}]})
    before = request_key(data)
    edits = list(reductions(data))
    assert any(
        edit.path == ("outer", 1, "x")
        and edit.request.body == {"outer": ["abc", {"x": 0, "y": True}]}
        for edit in edits
    )
    assert any(
        edit.operation == "remove_items" and edit.request.body == {"outer": []} for edit in edits
    )
    assert any(
        edit.operation == "remove_fields" and edit.request.body == {"outer": ["abc", {"y": True}]}
        for edit in edits
    )
    assert before == request_key(data)
    assert all(edit.location == "body" for edit in edits)


@pytest.mark.parametrize("value", ["abc", "а🚀б", "aaaaa"])
def test_strings_are_shortened_by_codepoint_deletion_not_byte_slicing(value: str) -> None:
    edits = [edit for edit in reductions(_body(value)) if edit.operation == "shorten_string"]
    assert edits[0].request.body == ""
    assert all(
        isinstance(edit.request.body, str) and len(edit.request.body) < len(value) for edit in edits
    )
    for index in range(len(value)):
        assert any(edit.request.body == value[:index] + value[index + 1 :] for edit in edits)


@pytest.mark.parametrize("value", [100, -100, 2, -1, 0.75, -3.5, 1e200, 5e-324])
def test_numeric_candidates_keep_type_and_move_towards_zero(value: int | float) -> None:
    candidates = [
        edit.request.body
        for edit in reductions(_body(value))
        if edit.operation == "simplify_scalar"
    ]
    assert candidates and candidates[0] == 0
    assert all(type(candidate) is type(value) for candidate in candidates)
    assert all(
        isinstance(candidate, (int, float)) and abs(candidate) < abs(value)
        for candidate in candidates
    )
    assert len(candidates) == len(set(candidates))


def test_negative_zero_and_boolean_simplification_do_not_mix_json_types() -> None:
    edits = [edit for edit in reductions(_body(-0.0)) if edit.operation == "simplify_scalar"]
    assert len(edits) == 1 and math.copysign(1, cast(float, edits[0].request.body)) == 1
    edits = [edit for edit in reductions(_body(True)) if edit.operation == "simplify_scalar"]
    assert len(edits) == 1 and edits[0].request.body is False
    values: tuple[JSONValue, ...] = (None, False, 0, 0.0, "", [], {})
    for value in values:
        assert [edit.operation for edit in reductions(_body(value))] == ["remove_body"]
    assert list(reductions(RequestData("GET", "/items"))) == []
