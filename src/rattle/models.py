"""Модели разобранной OpenAPI-схемы.

Модели заморожены. Словари и списки внутри них не меняются на месте:
мутации и сокращения копируют только путь к изменённому значению.
"""

from dataclasses import dataclass, field
from typing import Literal, TypeAlias

ParamLocation = Literal["path", "query", "header", "cookie"]
HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
SchemaType = Literal["any", "null", "boolean", "integer", "number", "string", "object", "array"]

JSONValue: TypeAlias = str | int | float | bool | None | list["JSONValue"] | dict[str, "JSONValue"]


@dataclass(frozen=True)
class SchemaSpec:
    """Тип значения и его ограничения."""

    schema_type: SchemaType = "any"
    nullable: bool = False
    enum: tuple[JSONValue, ...] = ()
    minimum: int | float | None = None
    maximum: int | float | None = None
    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None
    fmt: str | None = None
    required_fields: frozenset[str] = frozenset()
    properties: dict[str, "SchemaSpec"] = field(default_factory=dict)
    items: "SchemaSpec | None" = None
    is_recursive: bool = False


@dataclass(frozen=True)
class ParameterSpec:
    """Параметр запроса."""

    name: str
    location: ParamLocation
    required: bool
    schema: SchemaSpec
    style: str | None = None
    explode: bool | None = None
    allow_reserved: bool = False


@dataclass(frozen=True)
class RequestBodySpec:
    """JSON-тело запроса"""

    required: bool
    content_type: str
    schema: SchemaSpec


@dataclass(frozen=True)
class EndpointSpec:
    """Один эндпоинт API"""

    method: HttpMethod
    path: str
    parameters: tuple[ParameterSpec, ...] = ()
    request_body: RequestBodySpec | None = None


@dataclass(frozen=True)
class OpenAPISpec:
    """Разобранная OpenAPI-схема"""

    endpoints: tuple[EndpointSpec, ...]
    warnings: tuple[str, ...] = ()
