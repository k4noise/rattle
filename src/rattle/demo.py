"""Учебный сервер с намеренной ошибкой для проверки Rattle.
Запуск: `uvicorn rattle.demo:app --host 127.0.0.1 --port 8001`"""

from enum import StrEnum
from typing import Annotated

from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator


class _Item(StrEnum):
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
    return {"status": "ok"}


@app.post("/items/{item_id}/quote")
def quote(
    item_id: _Item,
    body: _Quote,
    trace: Annotated[str, Query(min_length=8, max_length=16)] = "rattle-demo",
    x_demo: Annotated[str, Header()] = "rattle-demo",
) -> JSONResponse:
    return JSONResponse({"item_id": item_id.value, "total": body.quantity * 100 // body.pack_size})
