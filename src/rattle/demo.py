"""Намеренно ошибочная локальная цель, не часть REST API Rattle.

Запускать отдельно: uvicorn rattle.demo:app --host 127.0.0.1 --port 8001.
OpenAPI генерируется FastAPI из типов и доступен на /openapi.json.
Валидатор счётчиков намеренно делит на значение до проверки границ: целый ноль
даёт стабильный 500. Состояния, файлов и внешних сетевых вызовов у цели нет.
"""

from enum import StrEnum
from typing import Annotated

from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator


class _Item(StrEnum):
    # Enum даже с одним элементом даёт enum, а Literal["demo"] дал бы const,
    # который парсер пока не поддерживает.
    demo = "demo"


_Count = Annotated[int, Field(ge=1, le=2)]


class _Quote(BaseModel):
    model_config = ConfigDict(strict=True)

    quantity: _Count
    pack_size: _Count = 1
    note: Annotated[str, Field(min_length=16, max_length=32)] = "optional context"
    tags: list[str] = Field(default_factory=list)

    @field_validator("quantity", "pack_size", mode="before")
    @classmethod
    def broken_count_check(cls, value: object) -> object:
        # Намеренный дефект: арифметика до валидации, а не после неё.
        # False и 0.0 не должны подменить целый 0.
        if type(value) is int:
            _ = 100 // value
        return value


app = FastAPI(title="Intentionally broken Rattle demo", docs_url=None, redoc_url=None)


@app.exception_handler(ZeroDivisionError)
async def intentional_failure(request: Request, error: ZeroDivisionError) -> JSONResponse:
    return JSONResponse(
        {"detail": "Intentional demo failure", "bug": "zero_quantity"}, status_code=500
    )


@app.get("/health", include_in_schema=False)
def health() -> dict[str, str]:
    """Явно разрешённый безопасный GET, не повтор мутирующего запроса."""
    return {"status": "ok"}


@app.post("/items/{item_id}/quote")
def quote(
    item_id: _Item,
    body: _Quote,
    trace: Annotated[str, Query(min_length=8, max_length=16)] = "rattle-demo",
    x_demo: Annotated[str, Header()] = "rattle-demo",
) -> JSONResponse:
    return JSONResponse({"item_id": item_id.value, "total": body.quantity * 100 // body.pack_size})
