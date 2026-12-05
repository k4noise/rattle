from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from rattle import __version__
from rattle._api_body import JobBodyLimitMiddleware
from rattle.exceptions import (
    InvalidOpenAPISpecError,
    JobCapacityError,
    JobManagerClosedError,
    JobNotFoundError,
    JobServiceError,
)
from rattle.job_models import (
    MAX_BODY_BYTES,
    MAX_VALIDATION_ERRORS,
    MAX_WARNING_LENGTH,
    CrashList,
    JobCreate,
    JobView,
    truncate,
)
from rattle.jobs import JobManager
from rattle.serialization import positive_int


def _manager(request: Request) -> JobManager:
    manager = getattr(request.app.state, "jobs", None)
    if not isinstance(manager, JobManager):
        raise JobManagerClosedError("REST API не запущен или уже закрывается")
    return manager


Manager = Annotated[JobManager, Depends(_manager)]

_JOB_ERROR_STATUS: dict[type[JobServiceError], HTTPStatus] = {
    JobNotFoundError: HTTPStatus.NOT_FOUND,
    JobCapacityError: HTTPStatus.CONFLICT,
}
_Responses = dict[int | str, dict[str, Any]]
_NOT_FOUND: _Responses = {HTTPStatus.NOT_FOUND: {"description": "Задание не найдено"}}
_UNAVAILABLE: _Responses = {HTTPStatus.SERVICE_UNAVAILABLE: {"description": "Менеджер не запущен"}}


def _failure(status: HTTPStatus, error: Exception) -> JSONResponse:
    detail, truncated = truncate(str(error))
    return JSONResponse(
        status_code=status, content={"detail": detail, "detail_truncated": truncated}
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

    application = FastAPI(title="Rattle", version=__version__, lifespan=lifespan, redoc_url=None)
    application.add_middleware(JobBodyLimitMiddleware, max_body_bytes=max_body_bytes)

    @application.exception_handler(JobServiceError)
    async def job_failure(request: Request, error: JobServiceError) -> JSONResponse:
        status = _JOB_ERROR_STATUS.get(type(error), HTTPStatus.SERVICE_UNAVAILABLE)
        return _failure(status, error)

    @application.exception_handler(InvalidOpenAPISpecError)
    async def invalid_spec(request: Request, error: InvalidOpenAPISpecError) -> JSONResponse:
        return _failure(HTTPStatus.UNPROCESSABLE_ENTITY, error)

    @application.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, error: RequestValidationError) -> JSONResponse:
        errors = error.errors()
        return JSONResponse(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            content={
                "detail": [
                    {
                        "loc": item["loc"],
                        "type": item["type"],
                        "msg": str(item["msg"])[:MAX_WARNING_LENGTH],
                    }
                    for item in errors[:MAX_VALIDATION_ERRORS]
                ],
                "detail_truncated": len(errors) > MAX_VALIDATION_ERRORS,
            },
        )

    @application.post(
        "/jobs",
        status_code=HTTPStatus.ACCEPTED,
        response_model=JobView,
        responses={
            HTTPStatus.CONFLICT: {"description": "Хранилище заполнено"},
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE: {"description": "Слишком большой HTTP-запрос"},
            HTTPStatus.UNSUPPORTED_MEDIA_TYPE: {"description": "Нужен JSON"},
            **_UNAVAILABLE,
        },
    )
    def create_job(payload: JobCreate, manager: Manager, response: Response) -> JobView:
        job = manager.submit(payload)
        response.headers["Location"] = f"/jobs/{job.id}"
        return job

    @application.get(
        "/jobs/{job_id}",
        response_model=JobView,
        description=(
            "Состояние и прогресс задания. Поле `crashes` считает все найденные падения, "
            "`crash_groups` — число групп. Запросы при сокращении в эти счётчики не входят."
        ),
        responses={**_NOT_FOUND, **_UNAVAILABLE},
    )
    def get_job(job_id: str, manager: Manager) -> JobView:
        return manager.get(job_id)

    @application.get(
        "/jobs/{job_id}/crashes",
        response_model=CrashList,
        description=(
            "Группы падений. Падения попадают в одну группу, если совпадают метод, адрес, "
            "путь и сигнатура ответа. Сокращается только первое падение группы, остальные "
            "увеличивают `occurrences`. Общая группа не доказывает общую причину."
        ),
        responses={**_NOT_FOUND, **_UNAVAILABLE},
    )
    def get_crashes(job_id: str, manager: Manager) -> CrashList:
        return manager.get_crashes(job_id)

    @application.delete(
        "/jobs/{job_id}",
        status_code=HTTPStatus.ACCEPTED,
        description=(
            "Отменяет задание. Отмена проверяется между запросами, текущий запрос не "
            "прерывается, поэтому при медленном ответе удаление может занять больше "
            "времени, чем `timeout`."
        ),
        responses={
            HTTPStatus.ACCEPTED: {
                "model": JobView,
                "description": "Отмена запрошена, задание удалится после текущего запроса",
            },
            HTTPStatus.NO_CONTENT: {"description": "Задание удалено"},
            **_NOT_FOUND,
            **_UNAVAILABLE,
        },
    )
    def delete_job(job_id: str, manager: Manager) -> Response:
        pending = manager.delete(job_id)
        if pending is None:
            return Response(status_code=HTTPStatus.NO_CONTENT)
        return JSONResponse(
            status_code=HTTPStatus.ACCEPTED, content=pending.model_dump(mode="json")
        )

    return application


app = create_app()
