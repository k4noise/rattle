"""Намеренно ошибочная локальная цель для демонстрации, не часть REST API Rattle.

Запускать отдельно: uvicorn rattle.demo:app --host 127.0.0.1 --port 8001.
При quantity=0 возвращает стабильный 500 до проверки диапазона. Другие неверные
данные отклоняет с 4xx; состояния, файлов и внешних сетевых вызовов у цели нет.
"""

import json
from typing import Annotated

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class _Quote(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    quantity: Annotated[int, Field(ge=1, le=2)]
    note: str = ""
    tags: list[str] = Field(default_factory=list)


app = FastAPI(
    title="Intentionally broken Rattle demo", docs_url=None, redoc_url=None, openapi_url=None
)


@app.get("/health")
def health() -> dict[str, str]:
    """Явно разрешённый безопасный GET, не повтор мутирующего запроса."""
    return {"status": "ok"}


@app.post("/items/{item_id}/quote")
async def quote(item_id: str, request: Request) -> JSONResponse:
    if item_id != "demo":
        return JSONResponse({"detail": "Unknown demo item"}, status_code=404)
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse({"detail": "Expected JSON"}, status_code=422)

    # Намеренный дефект до валидации; bool False не должен стать целым 0.
    if isinstance(body, dict) and type(body.get("quantity")) is int and body["quantity"] == 0:
        return JSONResponse(
            {"detail": "Intentional demo failure", "bug": "zero_quantity"}, status_code=500
        )
    try:
        data = _Quote.model_validate(body)
    except ValidationError:
        return JSONResponse(
            {"detail": "Expected quantity 1 or 2 and optional note/tags"}, status_code=422
        )
    return JSONResponse({"item_id": item_id, "total": data.quantity * 100})
