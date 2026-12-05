from collections.abc import Iterator
from contextlib import contextmanager

from rattle._mutations import request_mutations
from rattle._schema_values import SchemaValues, ValueLimits
from rattle.exceptions import GenerationLimitError, NoExampleError, RequestGenerationError
from rattle.models import EndpointSpec, JSONValue
from rattle.requests import GenerationWarning, MutationCase, RequestData, RequestParameter


@contextmanager
def _endpoint_errors(endpoint: EndpointSpec) -> Iterator[None]:
    try:
        yield
    except RecursionError as error:
        raise GenerationLimitError(
            f"{endpoint.method} {endpoint.path}: Превышена глубина стека генерации"
        ) from error
    except RequestGenerationError as error:
        raise type(error)(f"{endpoint.method} {endpoint.path}: {error}") from error


class RequestGenerator:
    """Генератор запросов. Лимиты отсчитываются заново на каждый вызов"""

    def __init__(
        self, *, max_depth: int = 32, max_nodes: int = 100_000, max_string_length: int = 4096
    ) -> None:
        self._limits = ValueLimits(max_depth, max_nodes, max_string_length)

    def build_base(self, endpoint: EndpointSpec) -> RequestData:
        """Строит базовый запрос. Пропущенные необязательные поля попадают в `warnings`"""
        with _endpoint_errors(endpoint):
            return self._base(endpoint, SchemaValues(self._limits))

    def generate(
        self, endpoint: EndpointSpec, *, limit: int = 100, base: RequestData | None = None
    ) -> Iterator[MutationCase]:
        """Лениво выдаёт до `limit` запросов, в каждом одна мутация"""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("limit должен быть неотрицательным целым числом")
        return self._generate(endpoint, limit, base)

    def _generate(
        self, endpoint: EndpointSpec, limit: int, base: RequestData | None
    ) -> Iterator[MutationCase]:
        if limit == 0:
            return
        values = SchemaValues(self._limits)
        with _endpoint_errors(endpoint):
            if base is None:
                base = self._base(endpoint, values)
            for count, case in enumerate(request_mutations(endpoint, base, values), start=1):
                yield case
                if count == limit:
                    return

    def _base(self, endpoint: EndpointSpec, values: SchemaValues) -> RequestData:
        parameters: list[RequestParameter] = []
        warnings: list[GenerationWarning] = []
        for parameter in endpoint.parameters:
            values.step()
            style = parameter.style or (
                "form" if parameter.location in {"query", "cookie"} else "simple"
            )
            explode = parameter.explode if parameter.explode is not None else style == "form"
            try:
                value = values.build(parameter.schema)
            except NoExampleError as error:
                if parameter.required or parameter.location == "path":
                    raise
                warnings.append(
                    GenerationWarning(
                        "omitted_optional",
                        parameter.location,
                        (parameter.name,),
                        f"Необязательный параметр пропущен: {error}",
                    )
                )
                continue
            warnings.extend(
                GenerationWarning(
                    warning.kind,
                    parameter.location,
                    (parameter.name, *warning.path),
                    warning.message,
                )
                for warning in values.warnings
            )
            parameters.append(
                RequestParameter(
                    parameter.name,
                    parameter.location,
                    value,
                    style,
                    explode,
                    parameter.allow_reserved,
                )
            )
        body: JSONValue = None
        has_body = False
        content_type = None
        if endpoint.request_body is not None:
            definition = endpoint.request_body
            try:
                body = values.build(definition.schema)
            except NoExampleError as error:
                if definition.required:
                    raise
                warnings.append(
                    GenerationWarning(
                        "omitted_optional", "body", (), f"Необязательное тело пропущено: {error}"
                    )
                )
            else:
                has_body = True
                content_type = definition.content_type
                warnings.extend(
                    GenerationWarning(warning.kind, "body", warning.path, warning.message)
                    for warning in values.warnings
                )
        return RequestData(
            endpoint.method,
            endpoint.path,
            tuple(parameters),
            body,
            has_body,
            content_type,
            warnings=tuple(warnings),
        )
