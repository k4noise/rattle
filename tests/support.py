from collections.abc import Callable, Iterator
from contextlib import contextmanager

import httpx
from fastapi.testclient import TestClient

from rattle.api import create_app
from rattle.job_models import MAX_BODY_BYTES, JobCreate, JobOptions
from rattle.jobs import JobManager

SPEC = """openapi: 3.0.3
paths:
  /items:
    get:
      parameters:
        - {name: q, in: query, required: true, schema: {type: integer, minimum: 1}}
"""

Handler = Callable[[httpx.Request], httpx.Response]


class TrackedTransport(httpx.MockTransport):
    closed = False

    def close(self) -> None:
        self.closed = True
        super().close()


def data(*, spec: str = SPEC, prefix: str = "", **options: object) -> JobCreate:
    return JobCreate(
        spec=spec, base_url="http://api.test" + prefix, options=JobOptions.model_validate(options)
    )


def payload(*, spec: str = SPEC, **options: object) -> dict[str, object]:
    return {"spec": spec, "base_url": "http://api.test", "options": options}


def _tracked(
    handler: Handler, transports: list[TrackedTransport]
) -> Callable[[], httpx.BaseTransport]:
    def factory() -> TrackedTransport:
        transport = TrackedTransport(handler)
        transports.append(transport)
        return transport

    return factory


@contextmanager
def managed(
    handler: Handler, *, max_jobs: int = 8
) -> Iterator[tuple[JobManager, list[TrackedTransport]]]:
    transports: list[TrackedTransport] = []
    with JobManager(max_jobs=max_jobs, transport_factory=_tracked(handler, transports)) as manager:
        yield manager, transports
    assert all(transport.closed for transport in transports)


@contextmanager
def api(
    handler: Handler | None = None, *, max_jobs: int = 8, max_body_bytes: int = MAX_BODY_BYTES
) -> Iterator[tuple[TestClient, JobManager, list[TrackedTransport]]]:
    transports: list[TrackedTransport] = []
    factory = _tracked(handler or (lambda request: httpx.Response(200)), transports)
    manager = JobManager(max_jobs=max_jobs, transport_factory=factory)
    with TestClient(
        create_app(manager_factory=lambda: manager, max_body_bytes=max_body_bytes)
    ) as client:
        yield client, manager, transports
    assert all(transport.closed for transport in transports)
