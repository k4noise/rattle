from http import HTTPStatus

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rattle.job_models import MAX_BODY_BYTES

_TOO_LARGE = HTTPStatus.REQUEST_ENTITY_TOO_LARGE


async def _reject(
    status: HTTPStatus, detail: str, scope: Scope, receive: Receive, send: Send
) -> None:
    await JSONResponse({"detail": detail}, status_code=status)(scope, receive, send)


class JobBodyLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_body_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.limit = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != "/jobs":
            await self.app(scope, receive, send)
            return
        headers = scope["headers"]
        lengths = [value for key, value in headers if key.lower() == b"content-length"]
        if lengths:
            if len(lengths) != 1 or not lengths[0].isdigit():
                await _reject(
                    HTTPStatus.BAD_REQUEST, "Некорректный Content-Length", scope, receive, send
                )
                return
            if int(lengths[0]) > self.limit:
                await _reject(_TOO_LARGE, "Превышен размер тела запроса", scope, receive, send)
                return
        media = (
            next((value for key, value in headers if key.lower() == b"content-type"), b"")
            .split(b";", 1)[0]
            .strip()
            .lower()
        )
        if media != b"application/json" and not (
            media.startswith(b"application/") and media.endswith(b"+json")
        ):
            await _reject(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Нужен application/json", scope, receive, send
            )
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self.limit:
                await _reject(_TOO_LARGE, "Превышен размер тела запроса", scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)
