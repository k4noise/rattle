import json
import re
from collections.abc import Callable
from urllib.parse import quote, urlsplit

import httpx

from rattle.exceptions import RequestSerializationError, UnsendableRequestError
from rattle.http_models import SerializedRequest
from rattle.models import JSONValue
from rattle.requests import RequestData, RequestParameter

_RESERVED = ":/?[]@!$&'()*+,;="
_AMBIGUOUS_QUERY = "#&+;"
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
_CONTROLLED_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "te",
        "trailer",
        "upgrade",
        "expect",
        "content-type",
    }
)


def http_url(value: str, *, allow_query: bool = False) -> httpx.URL:
    """Проверяет адрес из настроек: только http или https, без логина и пароля"""
    try:
        if not value or value != value.strip() or any(ord(char) < 32 for char in value):
            raise ValueError("URL содержит пробелы по краям или управляющие символы")
        parts = urlsplit(value)
        if "\\" in value or any(
            re.search(r"%(?![0-9a-fA-F]{2})", part) for part in (parts.path, parts.query)
        ):
            raise ValueError("URL содержит обратный слеш или некорректную последовательность %XX")
        if any(part in {".", ".."} for part in parts.path.split("/")):
            raise ValueError("Сегменты . и .. в URL изменили бы путь")
        url = httpx.URL(value)
        if url.scheme not in {"http", "https"} or not url.host:
            raise ValueError("Нужен абсолютный HTTP(S) URL")
        if url.port is not None and not 1 <= url.port <= 65_535:
            raise ValueError("Порт должен быть в диапазоне 1..65535")
        if "@" in parts.netloc or "#" in value or not allow_query and "?" in value:
            raise ValueError("URL не должен содержать логин и пароль, часть после # или query")
        return url
    except (httpx.InvalidURL, UnicodeError) as error:
        raise ValueError(f"Некорректный HTTP URL: {error}") from error


def positive_int(name: str, value: int, *, allow_zero: bool = False) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < (0 if allow_zero else 1):
        raise ValueError(f"Недопустимое значение {name}")


def _scalar(value: JSONValue) -> str:
    if isinstance(value, str):
        return value
    if value is None or isinstance(value, (list, dict)):
        raise UnsendableRequestError(
            "Null и вложенные коллекции параметров не имеют поддерживаемого представления"
        )
    return json.dumps(value, allow_nan=False)


def _simple(parameter: RequestParameter, encode: Callable[[str], str]) -> str:
    value = parameter.value
    if isinstance(value, list):
        return ",".join(encode(_scalar(item)) for item in value)
    if isinstance(value, dict):
        if parameter.explode:
            return ",".join(
                encode(key) + "=" + encode(_scalar(item)) for key, item in value.items()
            )
        return ",".join(
            component
            for key, item in value.items()
            for component in (encode(key), encode(_scalar(item)))
        )
    return encode(_scalar(value))


def _form(parameter: RequestParameter) -> list[tuple[str, str]]:
    name = quote(parameter.name, safe="")
    value = parameter.value
    ambiguous = _AMBIGUOUS_QUERY
    if not parameter.explode and isinstance(value, (list, dict)):
        ambiguous += ","

    def encode(text: str) -> str:
        if parameter.allow_reserved:
            for separator in ambiguous:
                if separator in text:
                    raise UnsendableRequestError(
                        f"allowReserved оставляет неоднозначный разделитель {separator!r} в query"
                    )
        return quote(text, safe=_RESERVED if parameter.allow_reserved else "")

    if parameter.explode and isinstance(value, (list, dict)):
        if not value:
            raise UnsendableRequestError(
                "Пустая exploded-коллекция привела бы к молчаливому пропуску параметра"
            )
        if isinstance(value, list):
            return [(name, encode(_scalar(item))) for item in value]
        return [(quote(key, safe=""), encode(_scalar(item))) for key, item in value.items()]
    return [(name, _simple(parameter, encode))]


def _header(name: str, value: str) -> tuple[str, str]:
    if not _TOKEN.fullmatch(name):
        raise RequestSerializationError("Некорректное имя HTTP-заголовка")
    if value != value.strip(" \t") or any(
        ord(char) < 32 and char != "\t" or ord(char) == 127 for char in value
    ):
        raise RequestSerializationError("Недопустимые пробелы или управляющие символы в заголовке")
    try:
        value.encode("latin-1")
    except UnicodeEncodeError as error:
        raise UnsendableRequestError("Значение заголовка не представимо в Latin-1") from error
    return name, value


class RequestSerializer:
    """Превращает запрос в байты для генератора или минимизатора"""

    def __init__(self, base_url: str, *, max_request_bytes: int = 1_048_576) -> None:
        positive_int("max_request_bytes", max_request_bytes)
        self.base_url = http_url(base_url)
        self.max_request_bytes = max_request_bytes

    def serialize(self, request: RequestData) -> SerializedRequest:
        try:
            return self._serialize(request)
        except RequestSerializationError:
            raise
        except (
            ValueError,
            TypeError,
            UnicodeError,
            RecursionError,
            OverflowError,
            httpx.InvalidURL,
        ) as error:
            raise RequestSerializationError(f"Не удалось сериализовать запрос: {error}") from error

    def _serialize(self, request: RequestData) -> SerializedRequest:
        path = request.path
        if not path.startswith("/") or "?" in path or "#" in path:
            raise RequestSerializationError("Нужен шаблон абсолютного пути без query и fragment")
        if re.search(r"%(?![0-9a-fA-F]{2})", path) or any(
            part in {".", ".."} for part in path.split("/")
        ):
            raise RequestSerializationError("Некорректные %XX или сегменты . и .. в пути")
        by_path: dict[str, str] = {}
        headers: list[tuple[str, str]] = []
        query: list[tuple[str, str]] = []
        cookies: list[tuple[str, str]] = []
        for parameter in request.parameters:
            if parameter.location == "path":
                by_path[parameter.name] = _simple(parameter, lambda text: quote(text, safe=""))
            elif parameter.location == "query":
                query.extend(_form(parameter))
            elif parameter.location == "cookie":
                cookies.extend(_form(parameter))
            else:
                if parameter.name.lower() in _CONTROLLED_HEADERS:
                    raise UnsendableRequestError("Заголовок управляется HTTP-отправителем")
                headers.append(_header(parameter.name, _simple(parameter, lambda text: text)))
        expected = {match.group(1) for match in _PLACEHOLDER.finditer(path)}
        if missing := expected - by_path.keys():
            raise UnsendableRequestError(
                "Нет значения path-параметра: " + ", ".join(sorted(missing))
            )
        if extra := by_path.keys() - expected:
            raise UnsendableRequestError("Лишний path-параметр: " + ", ".join(sorted(extra)))
        literal_parts = _PLACEHOLDER.split(path)
        encoded_path = "".join(
            by_path[part] if index % 2 else quote(part, safe="/%:@!$&'()*+,;=-._~")
            for index, part in enumerate(literal_parts)
        )
        if any(char in part for part in literal_parts[::2] for char in "{}"):
            raise UnsendableRequestError("Некорректные скобки в шаблоне пути")
        encoded_path = "/".join(
            "%2E" * len(part) if part in {".", ".."} else part for part in encoded_path.split("/")
        )
        raw_path = self.base_url.raw_path.removesuffix(b"/") + encoded_path.encode("ascii")
        if query:
            raw_path += b"?" + "&".join(name + "=" + value for name, value in query).encode("ascii")
        url = self.base_url.copy_with(raw_path=raw_path)
        if url.raw_path != raw_path:
            raise UnsendableRequestError("HTTP-клиент изменяет представление пути или query")
        if cookies:
            if any(name.lower() == "cookie" for name, _ in headers):
                raise RequestSerializationError("Cookie-заголовок конфликтует с cookie-параметрами")
            headers.append(
                _header("Cookie", "; ".join(name + "=" + value for name, value in cookies))
            )
        content = None
        if request.has_body:
            headers.append(_header("Content-Type", request.content_type or "application/json"))
            content = self._json(request.body)
        return SerializedRequest(request.method, str(url), tuple(headers), content)

    def _json(self, body: JSONValue) -> bytes:
        encoder = json.JSONEncoder(ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        chunks: list[str] = []
        size = 0
        for chunk in encoder.iterencode(body):
            size += len(chunk)
            if size > self.max_request_bytes:
                raise RequestSerializationError("Превышен размер тела запроса")
            chunks.append(chunk)
        return "".join(chunks).encode("ascii")
