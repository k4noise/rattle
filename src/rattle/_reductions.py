import json
import math
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, replace

from rattle.minimization_models import ReductionOperation
from rattle.models import JSONValue
from rattle.requests import JSONPath, MutationLocation, RequestData, replace_at


def request_key(data: RequestData) -> str:
    """Ключ для поиска одинаковых запросов"""
    return json.dumps(
        [
            data.method,
            data.path,
            [
                [
                    param.name,
                    param.location,
                    param.style,
                    param.explode,
                    param.allow_reserved,
                    param.value,
                ]
                for param in data.parameters
            ],
            data.has_body,
            data.content_type,
            data.body,
        ],
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    )


@dataclass(frozen=True)
class Reduction:
    operation: ReductionOperation
    request: RequestData
    location: MutationLocation | None = None
    path: JSONPath = ()


def _cuts(length: int) -> Iterator[tuple[int, int]]:
    """Диапазоны для удаления: сначала весь, потом половины, потом по одному элементу"""
    if length == 0:
        return
    pending = deque([(0, length)])
    while pending:
        start, stop = pending.popleft()
        yield start, stop
        if stop - start > 1:
            middle = (start + stop) // 2
            pending.extend(((start, middle), (middle, stop)))


def _numbers(value: int | float) -> Iterator[JSONValue]:
    if value == 0:
        if isinstance(value, float) and math.copysign(1, value) < 0:
            yield 0.0
        return
    sign = 1 if value > 0 else -1
    choices: tuple[int | float, ...]
    if isinstance(value, int):
        choices = (0, sign, sign * (abs(value) // 2), value - sign)
    else:
        choices = (0.0, float(sign), float(math.trunc(value)), value / 2)
    seen: set[int | float] = set()
    for smaller in choices:
        if abs(smaller) < abs(value) and smaller not in seen:
            seen.add(smaller)
            yield smaller


def _values(value: JSONValue) -> Iterator[tuple[JSONPath, JSONValue, ReductionOperation]]:
    if isinstance(value, bool):
        if value:
            yield (), False, "simplify_scalar"
    elif isinstance(value, (int, float)):
        for smaller in _numbers(value):
            yield (), smaller, "simplify_scalar"
    elif isinstance(value, str):
        for start, stop in _cuts(len(value)):
            yield (), value[:start] + value[stop:], "shorten_string"
    elif isinstance(value, list):
        for start, stop in _cuts(len(value)):
            yield (), value[:start] + value[stop:], "remove_items"
        for index, child in enumerate(value):
            for path, smaller, operation in _values(child):
                yield (index, *path), smaller, operation
    elif isinstance(value, dict):
        keys = list(value)
        for start, stop in _cuts(len(keys)):
            removed = set(keys[start:stop])
            yield (
                (),
                {key: child for key, child in value.items() if key not in removed},
                "remove_fields",
            )
        for key, child in value.items():
            for path, smaller, operation in _values(child):
                yield (key, *path), smaller, operation


def reductions(data: RequestData) -> Iterator[Reduction]:
    """Лениво перебирает сокращённые варианты запроса, не меняя исходный"""
    removable = [i for i, param in enumerate(data.parameters) if param.location != "path"]
    for start, stop in _cuts(len(removable)):
        removed = set(removable[start:stop])
        yield Reduction(
            "remove_parameters",
            replace(
                data,
                parameters=tuple(
                    param for i, param in enumerate(data.parameters) if i not in removed
                ),
            ),
        )
    if data.has_body:
        yield Reduction(
            "remove_body", replace(data, body=None, has_body=False, content_type=None), "body"
        )
    for index, parameter in enumerate(data.parameters):
        if parameter.location == "path":
            continue
        for path, smaller, operation in _values(parameter.value):
            parameters = list(data.parameters)
            parameters[index] = replace(parameter, value=replace_at(parameter.value, path, smaller))
            yield Reduction(
                operation,
                replace(data, parameters=tuple(parameters)),
                parameter.location,
                (parameter.name, *path),
            )
    if data.has_body:
        for path, smaller, operation in _values(data.body):
            yield Reduction(
                operation, replace(data, body=replace_at(data.body, path, smaller)), "body", path
            )
