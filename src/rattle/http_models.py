from dataclasses import dataclass
from typing import Literal

from rattle.models import HttpMethod
from rattle.requests import MutationCase

SendOutcome = Literal["response", "crash", "unsendable", "serialization_error", "network_error"]
ErrorKind = Literal[
    "serialization",
    "unsendable",
    "timeout",
    "connection",
    "response",
    "protocol",
    "network",
    "probe_limit",
]
Headers = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class SerializedRequest:
    """Запрос, готовый к отправке"""

    method: HttpMethod
    url: str
    headers: Headers = ()
    content: bytes | None = None


@dataclass(frozen=True)
class HTTPResponseData:
    """Ответ сервера. Тело хранится как пришло, без распаковки"""

    status_code: int
    headers: Headers = ()
    content: bytes = b""
    complete: bool = True
    truncated: bool = False
    peer_eof: bool = False


@dataclass(frozen=True)
class SendError:
    """Ошибка отправки: вид и текст."""

    kind: ErrorKind
    message: str


@dataclass(frozen=True)
class AvailabilityResult:
    """Результат проверки доступности цели"""

    url: str
    available: bool
    status_code: int | None = None
    error: SendError | None = None


@dataclass(frozen=True)
class SendResult:
    """Результат отправки одной мутации"""

    case: MutationCase
    outcome: SendOutcome
    request: SerializedRequest | None = None
    response: HTTPResponseData | None = None
    error: SendError | None = None
    availability: AvailabilityResult | None = None

    @property
    def is_crash(self) -> bool:
        return self.outcome == "crash"
