"""Валидируемый вход заданий и JSON-представления без изменяемых данных генератора."""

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


class APIModel(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", allow_inf_nan=False)


class JobOptions(APIModel):
    max_cases: Annotated[
        int, Field(ge=1, le=1000, description="Общий бюджет исходных вариантов на всё задание")
    ] = 100
    max_crashes: Annotated[
        int, Field(ge=1, le=20, description="Лимит групп падений, не общего числа повторений")
    ] = 10
    minimize: bool = True
    max_minimization_checks: Annotated[
        int,
        Field(
            ge=1, le=100, description="Бюджет send на группу, включая перепроверку первого падения"
        ),
    ] = 25
    timeout: Annotated[
        float,
        Field(
            gt=0,
            le=30,
            description=(
                "Секунды на отдельную сетевую операцию HTTPX, не общий deadline проверки "
                "или отмены; медленный непрерывный ответ может задержать DELETE и shutdown"
            ),
        ),
    ] = 5.0
    availability_timeout: Annotated[
        float,
        Field(
            gt=0,
            le=10,
            description="Секунды на отдельную сетевую операцию probe, не на весь безопасный GET",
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
                description="Известный безопасный GET того же origin; не угадывается",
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
            description="OpenAPI JSON/YAML строкой, до 1 МиБ UTF-8; URL документа не загружается",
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
        return cls(
            kind=error.kind,
            message=error.message[:4096],
            message_truncated=len(error.message) > 4096,
        )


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
            content_base64=None
            if data.content is None
            else b64encode(data.content).decode("ascii"),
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
            content_base64=b64encode(data.content).decode("ascii"),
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
            response=None
            if result.response is None
            else ResponseView.from_response(result.response),
            error=None if result.error is None else ErrorView.from_error(result.error),
            availability=None
            if result.availability is None
            else AvailabilityView.from_result(result.availability),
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
        default=0, description="Начатые вызовы send, включая минимизацию и ошибки данных, без probe"
    )
    minimization_checks: int = Field(
        default=0, description="Часть checks, относящаяся к минимизации"
    )
    crashes: int = Field(default=0, description="Все исходные падения, включая повторы")
    crash_groups: int = Field(default=0, description="Число групп по HTTP-цели и сигнатуре")
    responses: int = 0
    unsendable: int = 0
    serialization_errors: int = 0
    network_errors: int = 0


class JobError(APIModel):
    code: Literal["generation", "minimization", "target_unavailable", "internal"]
    message: str
    message_truncated: bool = False


JobStatus = Literal["queued", "running", "cancelling", "completed", "failed", "cancelled"]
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
        description="Число исходных падений группы, включая первое; без проверок минимизатора",
    )
    original: SendResultView
    minimization: MinimizationView


class CrashList(APIModel):
    job_id: str
    total: int = Field(description="Число групп, не сумма occurrences")
    crashes: tuple[CrashView, ...]
