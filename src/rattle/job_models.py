from base64 import b64encode
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from rattle.http_models import (
    AvailabilityResult,
    ErrorKind,
    Headers,
    HTTPResponseData,
    SendError,
    SendOutcome,
    SendResult,
    SerializedRequest,
)
from rattle.minimization_models import MinimizationStop
from rattle.models import HttpMethod
from rattle.requests import JSONPath, MutationKind, MutationLocation
from rattle.sending import HTTPSender

MAX_SPEC_BYTES = 1_048_576
MAX_BODY_BYTES = 2_097_152
MAX_MESSAGE_LENGTH = 4096
MAX_WARNING_LENGTH = 1024
MAX_WARNINGS = 100
MAX_VALIDATION_ERRORS = 50

JobStatus = Literal["queued", "running", "cancelling", "completed", "failed", "cancelled"]
JobErrorCode = Literal["generation", "minimization", "target_unavailable", "internal"]
JobStop = Literal[
    "completed",
    "case_limit",
    "crash_limit",
    "cancelled",
    "shutdown",
    "generation_error",
    "target_unavailable",
    "internal_error",
]


def truncate(text: str, limit: int = MAX_MESSAGE_LENGTH) -> tuple[str, bool]:
    return text[:limit], len(text) > limit


def _base64(content: bytes) -> str:
    return b64encode(content).decode("ascii")


class APIModel(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", allow_inf_nan=False)


class JobOptions(APIModel):
    max_cases: Annotated[
        int, Field(ge=1, le=1000, description="Сколько вариантов запроса проверить за всё задание")
    ] = 100
    max_crashes: Annotated[
        int,
        Field(
            ge=1,
            le=20,
            description="Сколько групп падений найти до остановки, повторы не считаются",
        ),
    ] = 10
    minimize: bool = True
    max_minimization_checks: Annotated[
        int,
        Field(
            ge=1,
            le=100,
            description=(
                "Сколько запросов отправить при сокращении одной группы, включая повтор исходного"
            ),
        ),
    ] = 25
    timeout: Annotated[
        float,
        Field(
            gt=0,
            le=30,
            description=(
                "Таймаут в секундах на одну сетевую операцию, а не на всю проверку. "
                "Медленный ответ может задержать отмену задания и остановку сервиса"
            ),
        ),
    ] = 5.0
    availability_timeout: Annotated[
        float,
        Field(
            gt=0,
            le=10,
            description="Таймаут в секундах на одну сетевую операцию при проверке доступности",
        ),
    ] = 2.0
    max_unavailable: Annotated[int, Field(ge=1, le=10)] = 3
    max_request_bytes: Annotated[int, Field(ge=1, le=262_144)] = 65_536
    max_response_bytes: Annotated[int, Field(ge=1, le=16_384)] = 4096


class JobTarget(APIModel):
    base_url: Annotated[str, Field(min_length=1, max_length=2048)]
    availability_url: (
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=2048,
                description="Адрес для проверки доступности: безопасный GET на том же сервере",
            ),
        ]
        | None
    ) = None
    options: JobOptions = Field(default_factory=JobOptions)

    @model_validator(mode="after")
    def valid_sender_configuration(self) -> "JobTarget":
        HTTPSender(
            self.base_url,
            availability_url=self.availability_url,
            timeout=self.options.timeout,
            availability_timeout=self.options.availability_timeout,
            max_unavailable=self.options.max_unavailable,
            max_request_bytes=self.options.max_request_bytes,
            max_response_bytes=self.options.max_response_bytes,
        )
        return self


class JobCreate(JobTarget):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "spec": (
                        "openapi: 3.0.3\npaths:\n  /items:\n    get:\n      parameters:\n"
                        "        - {name: q, in: query, required: true, "
                        "schema: {type: integer, minimum: 1}}\n"
                    ),
                    "base_url": "http://127.0.0.1:8001",
                    "options": {"max_cases": 20, "max_crashes": 3},
                }
            ]
        }
    )
    spec: Annotated[
        str,
        Field(
            min_length=1,
            max_length=MAX_SPEC_BYTES,
            description=(
                "Текст OpenAPI-схемы в JSON или YAML, до 1 МиБ. Ссылка на схему не загружается"
            ),
        ),
    ]

    @field_validator("spec")
    @classmethod
    def bounded_utf8_spec(cls, value: str) -> str:
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError as error:
            raise ValueError("Схема должна быть представима в UTF-8") from error
        if size > MAX_SPEC_BYTES or not value.strip():
            raise ValueError("Нужна непустая схема не более 1 МиБ UTF-8")
        return value


class ErrorView(APIModel):
    kind: ErrorKind
    message: str
    message_truncated: bool = False

    @classmethod
    def from_error(cls, error: SendError) -> "ErrorView":
        message, truncated = truncate(error.message)
        return cls(kind=error.kind, message=message, message_truncated=truncated)


class AvailabilityView(APIModel):
    url: str
    available: bool
    status_code: int | None = None
    error: ErrorView | None = None

    @classmethod
    def from_result(cls, result: AvailabilityResult) -> "AvailabilityView":
        return cls(
            url=result.url,
            available=result.available,
            status_code=result.status_code,
            error=None if result.error is None else ErrorView.from_error(result.error),
        )


class RequestView(APIModel):
    method: HttpMethod
    url: str
    headers: Headers
    content_base64: str | None

    @classmethod
    def from_request(cls, data: SerializedRequest) -> "RequestView":
        return cls(
            method=data.method,
            url=data.url,
            headers=data.headers,
            content_base64=None if data.content is None else _base64(data.content),
        )


class ResponseView(APIModel):
    status_code: int
    headers: Headers
    content_base64: str
    complete: bool
    truncated: bool
    peer_eof: bool

    @classmethod
    def from_response(cls, data: HTTPResponseData) -> "ResponseView":
        return cls(
            status_code=data.status_code,
            headers=data.headers,
            content_base64=_base64(data.content),
            complete=data.complete,
            truncated=data.truncated,
            peer_eof=data.peer_eof,
        )


class MutationView(APIModel):
    kind: MutationKind
    location: MutationLocation
    path: JSONPath


class SendResultView(APIModel):
    mutation: MutationView
    outcome: SendOutcome
    request: RequestView | None
    response: ResponseView | None
    error: ErrorView | None
    availability: AvailabilityView | None

    @classmethod
    def from_result(cls, result: SendResult) -> "SendResultView":
        return cls(
            mutation=MutationView(
                kind=result.case.kind, location=result.case.location, path=result.case.path
            ),
            outcome=result.outcome,
            request=None if result.request is None else RequestView.from_request(result.request),
            response=(
                None if result.response is None else ResponseView.from_response(result.response)
            ),
            error=None if result.error is None else ErrorView.from_error(result.error),
            availability=(
                None
                if result.availability is None
                else AvailabilityView.from_result(result.availability)
            ),
        )


class EndpointView(APIModel):
    method: HttpMethod
    path: str


class JobProgress(APIModel):
    endpoints_total: int
    endpoints_completed: int = 0
    current_endpoint: EndpointView | None = None
    cases_checked: int = 0
    checks: int = Field(
        default=0,
        description=(
            "Сколько запросов отправлено, включая сокращение. Проверки доступности не считаются"
        ),
    )
    minimization_checks: int = Field(
        default=0, description="Сколько из `checks` пришлось на сокращение"
    )
    crashes: int = Field(default=0, description="Все найденные падения, включая повторы")
    crash_groups: int = Field(default=0, description="Число групп падений")
    responses: int = 0
    unsendable: int = 0
    serialization_errors: int = 0
    network_errors: int = 0


class JobError(APIModel):
    code: JobErrorCode
    message: str
    message_truncated: bool = False


class JobView(APIModel):
    id: str
    status: JobStatus
    stop_reason: JobStop | None = None
    progress: JobProgress
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    warnings: tuple[str, ...] = ()
    warnings_truncated: bool = False
    error: JobError | None = None
    last_result: SendResultView | None = None


class MinimizationView(APIModel):
    state: Literal["pending", "running", "finished", "skipped", "failed"]
    stop_reason: MinimizationStop | Literal["disabled", "error"] | None = None
    checks: int = 0
    best: SendResultView | None = None
    error: JobError | None = None


class CrashView(APIModel):
    id: int
    occurrences: int = Field(
        default=1,
        ge=1,
        description=(
            "Сколько раз встретилось падение группы, включая первое, без запросов при сокращении"
        ),
    )
    original: SendResultView
    minimization: MinimizationView


class CrashList(APIModel):
    job_id: str
    total: int = Field(description="Число групп, а не сумма `occurrences`")
    crashes: tuple[CrashView, ...]
