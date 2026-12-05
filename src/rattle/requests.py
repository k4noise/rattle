from dataclasses import dataclass
from typing import Literal, TypeAlias

from rattle.models import HttpMethod, JSONValue, ParamLocation

JSONPath: TypeAlias = tuple[str | int, ...]
MutationKind = Literal[
    "missing_required",
    "wrong_type",
    "outside_enum",
    "below_minimum",
    "above_maximum",
    "too_short",
    "too_long",
]
MutationLocation = Literal[ParamLocation, "body"]
GenerationWarningKind = Literal["omitted_optional", "empty_array"]


@dataclass(frozen=True)
class RequestParameter:
    """Параметр запроса со значением"""

    name: str
    location: ParamLocation
    value: JSONValue
    style: str
    explode: bool
    allow_reserved: bool = False


@dataclass(frozen=True)
class GenerationWarning:
    """Предупреждение при построении базового запроса"""

    kind: GenerationWarningKind
    location: MutationLocation
    path: JSONPath
    message: str


@dataclass(frozen=True)
class RequestData:
    """Запрос до отправки по HTTP"""

    method: HttpMethod
    path: str
    parameters: tuple[RequestParameter, ...] = ()
    body: JSONValue = None
    has_body: bool = False
    content_type: str | None = None
    warnings: tuple[GenerationWarning, ...] = ()


@dataclass(frozen=True)
class MutationCase:
    """Запрос с одной мутацией и местом, где она сделана"""

    request: RequestData
    kind: MutationKind
    location: MutationLocation
    path: JSONPath


def replace_at(
    value: JSONValue, path: JSONPath, new: JSONValue = None, *, remove: bool = False
) -> JSONValue:
    """Копия `value`, где по пути `path` стоит `new` или ничего нет. Копируется только путь"""
    if not path:
        return new
    head, tail = path[0], path[1:]
    if isinstance(value, dict) and isinstance(head, str):
        copied_dict = dict(value)
        if remove and not tail:
            del copied_dict[head]
        else:
            copied_dict[head] = replace_at(value[head], tail, new, remove=remove)
        return copied_dict
    if isinstance(value, list) and isinstance(head, int):
        copied_list = list(value)
        if remove and not tail:
            del copied_list[head]
        else:
            copied_list[head] = replace_at(value[head], tail, new, remove=remove)
        return copied_list
    raise AssertionError("Путь не соответствует JSON-значению")
