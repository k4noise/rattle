"""Чистые сокращения RequestData и ограниченные независимые снимки JSON."""

import json
import math
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, replace

from rattle.exceptions import MinimizationLimitError, RequestMinimizationError
from rattle.http_models import SendResult
from rattle.minimization_models import ReductionOperation
from rattle.requests import JSONPath, JSONValue, MutationCase, MutationLocation, RequestData


@dataclass(frozen=True)
class ReductionLimits:
    max_nodes: int = 100_000
    max_depth: int = 64
    max_data_bytes: int = 1_048_576

    def __post_init__(self) -> None:
        for name, value in (
            ("max_nodes", self.max_nodes),
            ("max_depth", self.max_depth),
            ("max_data_bytes", self.max_data_bytes),
        ):
            minimum = 0 if name == "max_depth" else 1
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ValueError(f"Недопустимый лимит {name}")


class _Copy:
    def __init__(self, limits: ReductionLimits) -> None:
        self.limits = limits
        self.nodes = self.size = 0

    def _step(self, depth: int) -> None:
        self.nodes += 1
        if self.nodes > self.limits.max_nodes or depth > self.limits.max_depth:
            raise MinimizationLimitError("Превышен бюджет узлов или глубины данных запроса")

    def _grow(self, size: int) -> None:
        self.size += size
        if self.size > self.limits.max_data_bytes:
            raise MinimizationLimitError("Превышен размер данных запроса для минимизации")

    def value(
        self, value: object, depth: int = 0, active: frozenset[int] = frozenset()
    ) -> JSONValue:
        self._step(depth)
        if value is None or isinstance(value, (bool, int, float, str)):
            if isinstance(value, float) and not math.isfinite(value):
                raise RequestMinimizationError("Неконечное число в данных запроса")
            # Сначала дешёвая граница, чтобы не кодировать произвольно длинную строку.
            if isinstance(value, str) and len(value) > self.limits.max_data_bytes - self.size:
                raise MinimizationLimitError("Превышен размер строки запроса")
            self._grow(len(json.dumps(value, ensure_ascii=True, allow_nan=False)))
            return value
        if not isinstance(value, (dict, list)):
            raise RequestMinimizationError("Допускаются только JSON-значения")
        if id(value) in active:
            raise RequestMinimizationError("Цикл внутри данных запроса")
        self._grow(2 + len(value))
        if len(value) > self.limits.max_nodes - self.nodes:
            raise MinimizationLimitError("Превышен бюджет узлов данных запроса")
        active = active | {id(value)}
        if isinstance(value, list):
            return [self.value(child, depth + 1, active) for child in value]
        result: dict[str, JSONValue] = {}
        for key, child in value.items():
            if not isinstance(key, str):
                raise RequestMinimizationError("Ключ JSON-объекта должен быть строкой")
            self.value(key, depth + 1, active)
            result[key] = self.value(child, depth + 1, active)
        return result

    def case(self, case: MutationCase) -> MutationCase:
        data = case.request
        self.value(data.method)
        self.value(data.path)
        if data.content_type is not None:
            self.value(data.content_type)
        if (
            not isinstance(data.has_body, bool)
            or not data.has_body
            and (data.body is not None or data.content_type is not None)
        ):
            raise RequestMinimizationError("Метаданные тела противоречат has_body")
        parameters = []
        for parameter in data.parameters:
            self._step(0)
            self.value(parameter.name)
            parameters.append(replace(parameter, value=self.value(parameter.value)))
        for warning in data.warnings:
            self.value(warning.message)
        return replace(
            case,
            request=replace(
                data,
                parameters=tuple(parameters),
                body=self.value(data.body),
                warnings=tuple(data.warnings),
            ),
        )


def snapshot_case(case: MutationCase, limits: ReductionLimits) -> MutationCase:
    try:
        return _Copy(limits).case(case)
    except RecursionError as error:
        raise MinimizationLimitError("Превышена глубина стека копирования запроса") from error
    except (ValueError, OverflowError) as error:
        raise RequestMinimizationError(f"Некорректные данные запроса: {error}") from error


def snapshot_result(result: SendResult, limits: ReductionLimits) -> SendResult:
    # Остальные поля — frozen-модели из байтов, строк и кортежей, без вложенного JSON.
    return replace(result, case=snapshot_case(result.case, limits))


def request_key(data: RequestData) -> str:
    """Сохраняет порядок, JSON-типы, настройки параметров и отсутствие тела."""
    return json.dumps(
        [
            data.method,
            data.path,
            [
                [p.name, p.location, p.style, p.explode, p.allow_reserved, p.value]
                for p in data.parameters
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
    """Сначала весь диапазон, затем половины и одиночные элементы, без пустых срезов."""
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


def _replace(value: JSONValue, path: JSONPath, smaller: JSONValue) -> JSONValue:
    if not path:
        return smaller
    head, *tail = path
    if isinstance(value, dict) and isinstance(head, str):
        return {**value, head: _replace(value[head], tuple(tail), smaller)}
    if isinstance(value, list) and isinstance(head, int):
        result = list(value)
        result[head] = _replace(value[head], tuple(tail), smaller)
        return result
    raise AssertionError("Сокращение не соответствует пути JSON")


def reductions(data: RequestData) -> Iterator[Reduction]:
    """Ленивые чистые edits: не меняют вход, но могут разделять с ним нетронутые ветви.

    Проверяющему коду и пользователю передаются только независимые snapshot_case.
    Типы значений сохраняются, имена полей, метод и шаблон пути не меняются.
    Path-параметры не удаляются и не упрощаются, чтобы не перейти на другой маршрут.
    """
    removable = [i for i, p in enumerate(data.parameters) if p.location != "path"]
    for start, stop in _cuts(len(removable)):
        removed = set(removable[start:stop])
        yield Reduction(
            "remove_parameters",
            replace(
                data, parameters=tuple(p for i, p in enumerate(data.parameters) if i not in removed)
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
            parameters[index] = replace(parameter, value=_replace(parameter.value, path, smaller))
            yield Reduction(
                operation,
                replace(data, parameters=tuple(parameters)),
                parameter.location,
                (parameter.name, *path),
            )
    if data.has_body:
        for path, smaller, operation in _values(data.body):
            yield Reduction(
                operation, replace(data, body=_replace(data.body, path, smaller)), "body", path
            )
