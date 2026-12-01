"""Одна FIFO-очередь на процесс; сеть и генерация выполняются вне блокировки хранилища."""

import logging
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Condition, Event, Thread
from types import TracebackType
from typing import Self
from uuid import uuid4

import httpx

from rattle.crash_grouping import CrashKey, crash_key
from rattle.exceptions import (
    InvalidCrashError,
    JobCapacityError,
    JobManagerClosedError,
    JobNotFoundError,
    RequestGenerationError,
    RequestMinimizationError,
    TargetUnavailableError,
)
from rattle.generation import RequestGenerator
from rattle.http_models import SendResult
from rattle.job_models import (
    CrashList,
    CrashView,
    EndpointView,
    JobCreate,
    JobError,
    JobProgress,
    JobStop,
    JobTarget,
    JobView,
    MinimizationView,
    SendResultView,
)
from rattle.minimization import RequestMinimizer
from rattle.models import OpenAPISpec
from rattle.openapi import OpenAPIParser
from rattle.requests import MutationCase
from rattle.sending import HTTPSender
from rattle.serialization import positive_int

_LOG = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


def _error(code: str, error: Exception | str) -> JobError:
    message = str(error) or type(error).__name__
    return JobError.model_validate(
        {"code": code, "message": message[:4096], "message_truncated": len(message) > 4096}
    )


class _Cancelled(Exception):
    pass


@dataclass
class _Job:
    target: JobTarget
    spec: OpenAPISpec | None
    view: JobView
    cancel: Event = field(default_factory=Event)
    crashes: list[CrashView] = field(default_factory=list)
    crash_indices: dict[CrashKey, int] = field(default_factory=dict)
    warning_keys: set[str] = field(default_factory=set)
    delete_requested: bool = False
    done: bool = False


class JobManager:
    """Владеет одним рабочим потоком и HTTP-контекстами; start/close или with.

    Лимит включает queued, running и завершённые задания. DELETE running не освобождает
    место до выхода из with HTTPSender. Снимки API не содержат ссылок на JSON генератора.
    """

    def __init__(
        self,
        *,
        max_jobs: int = 8,
        transport_factory: Callable[[], httpx.BaseTransport] | None = None,
    ) -> None:
        positive_int("max_jobs", max_jobs)
        self._max_jobs, self._transport_factory = max_jobs, transport_factory
        self._condition = Condition()
        self._jobs: dict[str, _Job] = {}
        self._queue: deque[str] = deque()
        self._thread: Thread | None = None
        self._closed = False
        self._reservations = 0

    def start(self) -> None:
        with self._condition:
            if self._closed or self._thread is not None:
                raise JobManagerClosedError("Менеджер нельзя запустить повторно")
            self._thread = Thread(target=self._work, name="rattle-jobs", daemon=False)
            self._thread.start()

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Ждёт текущую проверку и закрытие клиента; общего deadline ожидания нет."""
        with self._condition:
            self._closed = True
            for job in self._jobs.values():
                if not job.done:
                    job.cancel.set()
                    if job.view.status == "queued":
                        self._finish(job, "shutdown")
                    else:
                        job.view = job.view.model_copy(update={"status": "cancelling"})
            self._queue.clear()
            self._condition.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join()

    def _accepting(self) -> None:
        if self._thread is None or self._closed:
            raise JobManagerClosedError(
                "Нужен запущенный менеджер, не закрывающийся в данный момент"
            )

    def submit(self, data: JobCreate) -> JobView:
        with self._condition:
            self._accepting()
            if len(self._jobs) + self._reservations >= self._max_jobs:
                raise JobCapacityError("Лимит заданий исчерпан; удалите ненужные задания")
            self._reservations += 1
        reserved = True
        try:
            spec = OpenAPIParser().parse(data.spec)
            target = JobTarget(
                base_url=data.base_url, availability_url=data.availability_url, options=data.options
            )
            with self._condition:
                self._accepting()
                job_id = uuid4().hex
                while job_id in self._jobs:
                    job_id = uuid4().hex
                job = _Job(
                    target,
                    spec,
                    JobView(
                        id=job_id,
                        status="queued",
                        created_at=_now(),
                        progress=JobProgress(endpoints_total=len(spec.endpoints)),
                    ),
                )
                self._warnings(job, spec.warnings)
                self._reservations -= 1
                reserved = False
                self._jobs[job_id] = job
                self._queue.append(job_id)
                self._condition.notify_all()
                return job.view.model_copy(deep=True)
        finally:
            if reserved:
                with self._condition:
                    self._reservations -= 1
                    self._condition.notify_all()

    def _lookup(self, job_id: str) -> _Job:
        try:
            return self._jobs[job_id]
        except KeyError as error:
            raise JobNotFoundError("Задание не найдено") from error

    def get(self, job_id: str) -> JobView:
        with self._condition:
            return self._lookup(job_id).view.model_copy(deep=True)

    def get_crashes(self, job_id: str) -> CrashList:
        with self._condition:
            job = self._lookup(job_id)
            return CrashList(
                job_id=job_id,
                total=len(job.crashes),
                crashes=tuple(c.model_copy(deep=True) for c in job.crashes),
            )

    def delete(self, job_id: str) -> JobView | None:
        with self._condition:
            job = self._lookup(job_id)
            if job.view.status == "queued":
                self._queue.remove(job_id)  # Не накапливаем tombstone при delete/submit в очереди.
                job.cancel.set()
                self._finish(job, "cancelled")
            if job.done:
                del self._jobs[job_id]
                self._condition.notify_all()
                return None
            job.delete_requested = True
            job.cancel.set()
            job.view = job.view.model_copy(update={"status": "cancelling"})
            self._condition.notify_all()
            return job.view.model_copy(deep=True)

    def wait(self, job_id: str, *, timeout: float = 5.0) -> JobView:
        """Программный интерфейс/тесты: без polling; REST GET никогда не ждёт завершения."""
        with self._condition:
            job = self._lookup(job_id)
            if not self._condition.wait_for(lambda: job.done, timeout=timeout):
                raise TimeoutError("Задание ещё не завершилось")
            return job.view.model_copy(deep=True)

    def _warnings(self, job: _Job, messages: Iterable[str]) -> None:
        warnings = list(job.view.warnings)
        truncated = job.view.warnings_truncated
        for message in messages:
            short = message[:1024]
            truncated |= len(message) > 1024
            if short in job.warning_keys:
                continue
            if len(warnings) == 100:
                truncated = True
                break
            warnings.append(short)
            job.warning_keys.add(short)
        job.view = job.view.model_copy(
            update={"warnings": tuple(warnings), "warnings_truncated": truncated}
        )

    @staticmethod
    def _guard(job: _Job) -> None:
        if job.cancel.is_set():
            raise _Cancelled

    def _send(
        self, job: _Job, sender: HTTPSender, case: MutationCase, minimization: int | None = None
    ) -> SendResult:
        with self._condition:
            p = job.view.progress
            job.view = job.view.model_copy(
                update={
                    "progress": p.model_copy(
                        update={
                            "checks": p.checks + 1,
                            "minimization_checks": p.minimization_checks
                            + (minimization is not None),
                        }
                    )
                }
            )
            self._warnings(
                job,
                (
                    f"{case.request.method} {case.request.path}: {w.location} {w.path}: {w.message}"
                    for w in case.request.warnings
                ),
            )
            if minimization is not None:
                record = job.crashes[minimization]
                job.crashes[minimization] = record.model_copy(
                    update={
                        "minimization": record.minimization.model_copy(
                            update={"checks": record.minimization.checks + 1}
                        )
                    }
                )
            self._condition.notify_all()
        try:
            result = sender.send(case)
        except TargetUnavailableError as error:
            self._record(job, error.last_result, minimization is not None)
            raise
        self._record(job, result, minimization is not None)
        return result

    def _record(self, job: _Job, result: SendResult, minimized: bool) -> None:
        view = SendResultView.from_result(result)
        key = None
        if not minimized and result.is_crash:
            key = crash_key(result)
            if key is None:
                raise InvalidCrashError("Отправитель вернул crash без сигнатуры или HTTP-цели")
        with self._condition:
            progress = job.view.progress
            if not minimized:
                if key is not None:
                    self._group_crash(job, key, view)
                field_name = {
                    "response": "responses",
                    "crash": "crashes",
                    "unsendable": "unsendable",
                    "serialization_error": "serialization_errors",
                    "network_error": "network_errors",
                }[result.outcome]
                progress = progress.model_copy(
                    update={
                        "cases_checked": progress.cases_checked + 1,
                        "crash_groups": len(job.crashes),
                        field_name: getattr(progress, field_name) + 1,
                    }
                )
            job.view = job.view.model_copy(update={"last_result": view, "progress": progress})
            self._condition.notify_all()

    @staticmethod
    def _group_crash(job: _Job, key: CrashKey, view: SendResultView) -> None:
        # Под condition вместе со счётчиками _record; снимки повторов не накапливаются.
        index = job.crash_indices.get(key)
        if index is not None:
            record = job.crashes[index]
            job.crashes[index] = record.model_copy(update={"occurrences": record.occurrences + 1})
            return
        index = len(job.crashes)
        job.crash_indices[key] = index
        job.crashes.append(
            CrashView(
                id=index + 1,
                original=view,
                minimization=MinimizationView(
                    state="pending" if job.target.options.minimize else "skipped",
                    stop_reason=None if job.target.options.minimize else "disabled",
                ),
            )
        )

    def _minimize_crash(self, job: _Job, result: SendResult, sender: HTTPSender) -> bool:
        options = job.target.options
        key = crash_key(result)
        assert key is not None  # Проверено до регистрации исходного результата в _record.
        with self._condition:
            index = job.crash_indices[key]
            record = job.crashes[index]
            if record.minimization.state != "pending":
                return False
            job.crashes[index] = record.model_copy(
                update={"minimization": record.minimization.model_copy(update={"state": "running"})}
            )
            self._condition.notify_all()
        try:
            reduced = RequestMinimizer(max_checks=options.max_minimization_checks).minimize(
                result,
                lambda case: self._send(job, sender, case, index),
                should_stop=job.cancel.is_set,
            )
        except Exception as error:
            with self._condition:
                job.crashes[index] = job.crashes[index].model_copy(
                    update={
                        "minimization": MinimizationView(
                            state="failed",
                            stop_reason="error",
                            checks=job.crashes[index].minimization.checks,
                            error=_error("minimization", error),
                        )
                    }
                )
            if isinstance(error, RequestMinimizationError):
                return False
            raise
        with self._condition:
            job.crashes[index] = job.crashes[index].model_copy(
                update={
                    "minimization": MinimizationView(
                        state="finished",
                        stop_reason=reduced.stop_reason,
                        checks=reduced.checks,
                        best=None
                        if reduced.best is None
                        else SendResultView.from_result(reduced.best),
                    )
                }
            )
            self._condition.notify_all()
        return reduced.stop_reason == "target_unavailable"

    def _execute(self, job: _Job) -> JobStop:
        self._guard(job)
        assert job.spec is not None
        spec, target, options = job.spec, job.target, job.target.options
        transport = None if self._transport_factory is None else self._transport_factory()
        with HTTPSender(
            target.base_url,
            availability_url=target.availability_url,
            timeout=options.timeout,
            availability_timeout=options.availability_timeout,
            max_unavailable=options.max_unavailable,
            max_request_bytes=options.max_request_bytes,
            max_response_bytes=options.max_response_bytes,
            transport=transport,
        ) as sender:
            generator = RequestGenerator()
            for endpoint in spec.endpoints:
                self._guard(job)
                with self._condition:
                    job.view = job.view.model_copy(
                        update={
                            "progress": job.view.progress.model_copy(
                                update={
                                    "current_endpoint": EndpointView(
                                        method=endpoint.method, path=endpoint.path
                                    )
                                }
                            )
                        }
                    )
                remaining = options.max_cases - job.view.progress.cases_checked
                warnings = generator.build_base(endpoint).warnings
                with self._condition:
                    self._warnings(
                        job,
                        (
                            f"{endpoint.method} {endpoint.path}: {w.location} {w.path}: {w.message}"
                            for w in warnings
                        ),
                    )
                iterator = generator.generate(endpoint, limit=remaining)
                while True:
                    self._guard(job)
                    if job.view.progress.cases_checked >= options.max_cases:
                        return "case_limit"
                    try:
                        case = next(iterator)
                    except StopIteration:
                        break
                    self._guard(job)
                    result = self._send(job, sender, case)
                    if result.is_crash:
                        if self._minimize_crash(job, result, sender):
                            return "target_unavailable"
                        self._guard(job)
                        if len(job.crashes) >= options.max_crashes:
                            return "crash_limit"
                with self._condition:
                    job.view = job.view.model_copy(
                        update={
                            "progress": job.view.progress.model_copy(
                                update={
                                    "endpoints_completed": job.view.progress.endpoints_completed + 1
                                }
                            )
                        }
                    )
            return "completed"

    def _finish(self, job: _Job, reason: JobStop, error: JobError | None = None) -> None:
        cancelled = job.cancel.is_set()
        if cancelled and reason != "shutdown":
            reason = "shutdown" if self._closed and not job.delete_requested else "cancelled"
        failed = reason in {"generation_error", "target_unavailable", "internal_error"}
        job.view = job.view.model_copy(
            update={
                "status": "cancelled" if cancelled else "failed" if failed else "completed",
                "stop_reason": reason,
                "error": error,
                "finished_at": _now(),
                "progress": job.view.progress.model_copy(update={"current_endpoint": None}),
            }
        )
        job.spec = None  # Освобождаем схему, завершённое задание хранит только результаты.
        job.done = True
        if job.delete_requested:
            self._jobs.pop(job.view.id, None)
        self._condition.notify_all()

    def _work(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or bool(self._queue))
                if self._closed:
                    return
                job = self._jobs[self._queue.popleft()]
                job.view = job.view.model_copy(update={"status": "running", "started_at": _now()})
                self._condition.notify_all()
            reason: JobStop = "internal_error"
            failure = None
            try:
                reason = self._execute(job)
                if reason == "target_unavailable":
                    failure = _error(
                        "target_unavailable", "Целевой API недоступен во время минимизации"
                    )
            except _Cancelled:
                reason = "cancelled"
            except TargetUnavailableError as error:
                reason, failure = "target_unavailable", _error("target_unavailable", error)
            except RequestGenerationError as error:
                reason, failure = "generation_error", _error("generation", error)
            except Exception as error:
                _LOG.exception("Job %s failed", job.view.id)
                reason, failure = "internal_error", _error("internal", error)
            finally:
                with self._condition:
                    self._finish(job, reason, failure)
