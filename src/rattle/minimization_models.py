"""Критерий сохранения падения и история ограниченной минимизации."""

from dataclasses import dataclass
from typing import Literal

from rattle.http_models import SendResult
from rattle.requests import JSONPath, MutationLocation

CrashKind = Literal["http_status", "read_error", "peer_eof"]
ReductionOperation = Literal[
    "recheck",
    "remove_parameters",
    "remove_body",
    "remove_fields",
    "remove_items",
    "shorten_string",
    "simplify_scalar",
]
MinimizationStop = Literal[
    "completed",
    "not_reproduced",
    "check_limit",
    "candidate_limit",
    "target_unavailable",
    "cancelled",
]


@dataclass(frozen=True)
class CrashSignature:
    """Точный статус; обрыв дополнительно различает ReadError и protocol EOF.

    Совпадение сигнатуры не доказывает совпадение внутренней причины ошибки API.
    """

    kind: CrashKind
    status_code: int


def crash_signature(result: SendResult) -> CrashSignature | None:
    """Не повышает сетевые/протокольные ошибки до падений, не доверяет одному outcome."""
    response = result.response
    if not result.is_crash or result.request is None or response is None:
        return None
    if 500 <= response.status_code <= 599:
        return CrashSignature("http_status", response.status_code)
    if (
        response.complete
        or response.truncated
        or result.error is None
        or result.availability is None
        or not result.availability.available
    ):
        return None
    if result.error.kind == "response":
        return CrashSignature("read_error", response.status_code)
    if result.error.kind == "protocol" and response.peer_eof:
        return CrashSignature("peer_eof", response.status_code)
    return None


@dataclass(frozen=True)
class MinimizationStep:
    operation: ReductionOperation
    result: SendResult
    accepted: bool
    location: MutationLocation | None = None
    path: JSONPath = ()


@dataclass(frozen=True)
class MinimizationResult:
    """best отсутствует, если перепроверка не подтвердила исходный запрос.

    Вложенный JSON остаётся изменяемым, но original, best и шаги имеют независимые копии.
    completed означает исчерпание поддерживаемых сокращений, не глобальный минимум.
    """

    original: SendResult
    signature: CrashSignature
    best: SendResult | None
    steps: tuple[MinimizationStep, ...]
    stop_reason: MinimizationStop

    @property
    def checks(self) -> int:
        return len(self.steps)

    @property
    def reproduced(self) -> bool:
        return self.best is not None

    @property
    def reduced(self) -> bool:
        return any(step.accepted and step.operation != "recheck" for step in self.steps)
