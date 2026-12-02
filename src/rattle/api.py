"""Локальный REST API. Один процесс/worker; авторизации и постоянного хранилища нет."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from rattle._api_body import JobBodyLimitMiddleware
from rattle.exceptions import (
    InvalidOpenAPISpecError,
    JobCapacityError,
    JobManagerClosedError,
    JobNotFoundError,
    JobServiceError,
)
from rattle.job_models import MAX_BODY_BYTES, CrashList, JobCreate, JobView
from rattle.jobs import JobManager
from rattle.serialization import positive_int


def _manager(request: Request) -> JobManager:
    manager = getattr(request.app.state, "jobs", None)
    if not isinstance(manager, JobManager):
        raise JobManagerClosedError("REST API не запущен или уже закрывается")
    return manager


Manager = Annotated[JobManager, Depends(_manager)]


def _failure(status: int, error: Exception) -> JSONResponse:
    text = str(error)
    return JSONResponse(
        status_code=status, content={"detail": text[:4096], "detail_truncated": len(text) > 4096}
    )


def create_app(
    *,
    manager_factory: Callable[[], JobManager] = JobManager,
    max_body_bytes: int = MAX_BODY_BYTES,
) -> FastAPI:
    positive_int("max_body_bytes", max_body_bytes)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        manager = manager_factory()
        manager.start()
        application.state.jobs = manager
        try:
            yield
        finally:
            application.state.jobs = None
            await run_in_threadpool(manager.close)

    application = FastAPI(title="Rattle", version="0.1.0", lifespan=lifespan, redoc_url=None)
    application.add_middleware(JobBodyLimitMiddleware, max_body_bytes=max_body_bytes)

    @application.exception_handler(JobServiceError)
    async def job_failure(request: Request, error: JobServiceError) -> JSONResponse:
        if isinstance(error, JobNotFoundError):
            status = 404
        elif isinstance(error, JobCapacityError):
            status = 409
        else:
            status = 503
        return _failure(status, error)

    @application.exception_handler(InvalidOpenAPISpecError)
    async def invalid_spec(request: Request, error: InvalidOpenAPISpecError) -> JSONResponse:
        return _failure(422, error)

    @application.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, error: RequestValidationError) -> JSONResponse:
        errors = error.errors()
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {"loc": item["loc"], "type": item["type"], "msg": str(item["msg"])[:1024]}
                    for item in errors[:50]
                ],
                "detail_truncated": len(errors) > 50,
            },
        )

    @application.post(
        "/jobs",
        status_code=202,
        response_model=JobView,
        responses={
            409: {"description": "Хранилище заполнено"},
            413: {"description": "Слишком большой HTTP-запрос"},
            415: {"description": "Нужен JSON"},
            503: {"description": "Менеджер не запущен"},
        },
    )
    def submit(payload: JobCreate, manager: Manager, response: Response) -> JobView:
        job = manager.submit(payload)
        response.headers["Location"] = f"/jobs/{job.id}"
        return job

    @application.get(
        "/jobs/{job_id}",
        response_model=JobView,
        description=(
            "Состояние и прогресс: crashes считает все исходные падения, crash_groups — группы. "
            "Проверки минимизатора в эти два счётчика не входят."
        ),
        responses={
            404: {"description": "Задание не найдено"},
            503: {"description": "Менеджер не запущен"},
        },
    )
    def status(job_id: str, manager: Manager) -> JobView:
        return manager.get(job_id)

    @application.get(
        "/jobs/{job_id}/crashes",
        response_model=CrashList,
        description=(
            "Группы по методу, origin, точному encoded path без query и сигнатуре падения. "
            "total — число групп; occurrences включает первое исходное падение, но не "
            "минимизацию. Хранятся первый исходный результат и его минимизация; повторы "
            "не минимизируются заново. Совпадение ключа не доказывает общую причину сбоя."
        ),
        responses={
            404: {"description": "Задание не найдено"},
            503: {"description": "Менеджер не запущен"},
        },
    )
    def crashes(job_id: str, manager: Manager) -> CrashList:
        return manager.get_crashes(job_id)

    @application.delete(
        "/jobs/{job_id}",
        status_code=202,
        description=(
            "Отмена между проверками, без принудительного обрыва текущего запроса. "
            "Общего deadline нет: медленный непрерывный ответ может задержать удаление "
            "и shutdown значительно дольше timeout; место занято до закрытия клиента."
        ),
        responses={
            202: {
                "model": JobView,
                "description": "Остановка запрошена; удаление после закрытия клиента",
            },
            204: {"description": "Задание удалено"},
            404: {"description": "Задание не найдено"},
            503: {"description": "Менеджер не запущен"},
        },
    )
    def delete(job_id: str, manager: Manager) -> Response:
        pending = manager.delete(job_id)
        if pending is None:
            return Response(status_code=204)
        return JSONResponse(status_code=202, content=pending.model_dump(mode="json"))

    return application


app = create_app()
