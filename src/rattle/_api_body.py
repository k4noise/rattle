"""Ограничение фактически прочитанного HTTP-тела до JSON/Pydantic, не только Content-Length."""

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rattle.job_models import MAX_BODY_BYTES


class JobBodyLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_body_bytes: int = MAX_BODY_BYTES) -> None:
        self.app, self.limit = app, max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != "/jobs":
            await self.app(scope, receive, send)
            return
        headers = scope["headers"]
        lengths = [value for key, value in headers if key.lower() == b"content-length"]
        if lengths:
            try:
                if len(lengths) != 1 or not lengths[0].isdigit():
                    raise ValueError
                length = int(lengths[0])
            except ValueError:
                await JSONResponse({"detail": "Некорректный Content-Length"}, status_code=400)(
                    scope, receive, send
                )
                return
            if length > self.limit:
                await JSONResponse({"detail": "Превышен размер тела запроса"}, status_code=413)(
                    scope, receive, send
                )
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
            await JSONResponse({"detail": "Нужен application/json"}, status_code=415)(
                scope, receive, send
            )
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self.limit:
                await JSONResponse({"detail": "Превышен размер тела запроса"}, status_code=413)(
                    scope, receive, send
                )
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
