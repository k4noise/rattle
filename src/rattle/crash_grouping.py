"""Ключ похожих результатов: HTTP-цель и точная сигнатура, не причина ошибки API."""

from dataclasses import dataclass
from urllib.parse import urlsplit

from rattle.http_models import SendResult
from rattle.minimization_models import CrashSignature, crash_signature
from rattle.models import HttpMethod


@dataclass(frozen=True)
class CrashKey:
    method: HttpMethod
    origin: tuple[str, str, int]
    path: str
    signature: CrashSignature


def crash_key(result: SendResult) -> CrashKey | None:
    """Берёт цель из HTTP-снимка, не из шаблона пути или данных мутации.

    Query, заголовки, тело и метаданные мутации не участвуют. Encoded path не
    декодируется и не нормализуется; виды падений определяет общий crash_signature.
    Неподтверждённый crash или не-HTTP-снимок не получает ключа.
    """
    signature = crash_signature(result)
    if signature is None:
        return None
    assert result.request is not None
    try:
        url = urlsplit(result.request.url)
        host, port = url.hostname, url.port
        if (
            url.scheme not in {"http", "https"}
            or not host
            or url.username is not None
            or url.fragment
            or port is not None
            and not 1 <= port <= 65_535
        ):
            return None
    except ValueError:
        return None
    origin = (url.scheme, host, port if port is not None else 443 if url.scheme == "https" else 80)
    return CrashKey(result.request.method, origin, url.path or "/", signature)
