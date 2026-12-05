import json
import socket
from base64 import b64decode
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Event, Thread

import httpx
import pytest

from rattle.exceptions import (
    InvalidOpenAPISpecError,
    JobCapacityError,
    JobManagerClosedError,
    JobNotFoundError,
)
from rattle.job_models import JobCreate, JobOptions
from rattle.jobs import JobManager
from rattle.openapi import OpenAPIParser

SPEC = """openapi: 3.0.3
paths:
  /items:
    post:
      parameters:
        - {name: q, in: query, required: true, schema: {type: integer, minimum: 1, maximum: 3}}
      requestBody:
        required: true
        content:
          application/json:
            schema:
              type: object
              properties: {value: {type: integer}, extra: {type: string}}
"""


def data(*, spec: str = SPEC, prefix: str = "", **options: object) -> JobCreate:
    return JobCreate(
        spec=spec, base_url="http://api.test" + prefix, options=JobOptions.model_validate(options)
    )


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Job tests must not connect to sockets")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


class TrackedTransport(httpx.MockTransport):
    closed = False

    def close(self) -> None:
        self.closed = True
        super().close()


@contextmanager
def managed(
    handler: Callable[[httpx.Request], httpx.Response], *, max_jobs: int = 8
) -> Iterator[tuple[JobManager, list[TrackedTransport]]]:
    transports: list[TrackedTransport] = []

    def factory() -> TrackedTransport:
        transport = TrackedTransport(handler)
        transports.append(transport)
        return transport

    with JobManager(max_jobs=max_jobs, transport_factory=factory) as manager:
        yield manager, transports
    assert all(transport.closed for transport in transports)


def test_sequential_pipeline_completes_and_returns_independent_status_snapshots() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    with managed(handler) as (manager, transports):
        submitted = manager.submit(data(minimize=False))
        result = manager.wait(submitted.id)
        assert submitted.status == "queued" and submitted.finished_at is None
        assert result.status == "completed" and result.stop_reason == "completed"
        p = result.progress
        assert p.cases_checked == p.checks == p.responses == len(requests)
        assert p.cases_checked > 3 and p.minimization_checks == p.crashes == 0
        assert p.endpoints_total == p.endpoints_completed == 1 and p.current_endpoint is None
        assert result.started_at is not None and result.finished_at is not None
        assert result.created_at <= result.started_at <= result.finished_at
        assert len(transports) == 1 and transports[0].closed
        assert manager.get_crashes(result.id).total == 0
        altered = result.model_copy(update={"status": "failed"})
        assert altered.status == "failed" and manager.get(result.id).status == "completed"
        manager.delete(result.id)
        with pytest.raises(JobNotFoundError):
            manager.get(result.id)


def test_invalid_spec_does_not_reserve_capacity_or_open_a_client() -> None:
    with managed(lambda request: httpx.Response(200), max_jobs=1) as (manager, transports):
        with pytest.raises(InvalidOpenAPISpecError):
            manager.submit(data(spec="not an OpenAPI document"))
        assert transports == []
        good = manager.submit(data(max_cases=1))
        manager.wait(good.id)
        with pytest.raises(JobCapacityError):
            manager.submit(data())
        manager.delete(good.id)
        manager.wait(manager.submit(data(max_cases=1)).id)


def test_jobs_run_fifo_and_only_one_job_owns_a_client_at_a_time() -> None:
    entered, release = Event(), Event()
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if not entered.is_set():
            entered.set()
            assert release.wait(4)
        return httpx.Response(200)

    with managed(handler) as (manager, transports):
        try:
            first = manager.submit(data(prefix="/one", max_cases=2))
            assert entered.wait(3)
            second = manager.submit(data(prefix="/two", max_cases=2))
            third = manager.submit(data(prefix="/three", max_cases=2))
            assert manager.get(second.id).status == manager.get(third.id).status == "queued"
            assert len(transports) == 1 and not transports[0].closed
            with pytest.raises(TimeoutError):
                manager.wait(first.id, timeout=0)
            release.set()
            for job in (first, second, third):
                assert manager.wait(job.id).stop_reason == "case_limit"
            assert paths == ["/one/items"] * 2 + ["/two/items"] * 2 + ["/three/items"] * 2
        finally:
            release.set()


def test_queued_deletion_frees_capacity_without_tombstones_or_target_io() -> None:
    entered, release = Event(), Event()
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        entered.set()
        assert release.wait(4)
        return httpx.Response(200)

    with managed(handler, max_jobs=2) as (manager, transports):
        try:
            active = manager.submit(data())
            assert entered.wait(3)
            for _ in range(30):
                queued = manager.submit(data())
                assert manager.delete(queued.id) is None
                with pytest.raises(JobNotFoundError):
                    manager.get(queued.id)
            assert len(manager._queue) == 0
            cancelling = manager.delete(active.id)
            assert cancelling is not None and cancelling.status == "cancelling"
            assert manager.get(active.id).status == "cancelling" and not transports[0].closed
            queued = manager.submit(data())
            with pytest.raises(JobCapacityError):
                manager.submit(data())
            assert manager.delete(queued.id) is None
            release.set()
        finally:
            release.set()
    assert len(calls) == 1
    with pytest.raises(JobNotFoundError):
        manager.get(active.id)


@pytest.mark.parametrize("max_cases", [1, 2])
def test_primary_case_budget_is_global_and_does_not_run_an_extra_case(max_cases: int) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(400)

    with managed(handler) as (manager, _):
        result = manager.wait(manager.submit(data(max_cases=max_cases)).id)
        assert result.stop_reason == "case_limit" and result.progress.cases_checked == max_cases
        assert len(calls) == result.progress.checks == max_cases


def test_crash_is_minimized_and_only_primary_crashes_count_towards_the_limit() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500, content=b"\xfffailure")

    with managed(handler) as (manager, _):
        result = manager.wait(manager.submit(data(max_crashes=1)).id)
        crashes = manager.get_crashes(result.id)
        assert result.status == "completed" and result.stop_reason == "crash_limit"
        assert result.progress.crashes == result.progress.cases_checked == crashes.total == 1
        crash = crashes.crashes[0]
        best = crash.minimization.best
        assert crash.original.request is not None and best is not None and best.request is not None
        assert (
            crash.original.request.content_base64 is not None
            and best.request.content_base64 is None
        )
        assert (
            crash.original.response is not None
            and b64decode(crash.original.response.content_base64) == b"\xfffailure"
        )
        assert crash.minimization.stop_reason == "completed"
        assert result.progress.minimization_checks == crash.minimization.checks
        assert len(calls) == result.progress.checks == 1 + crash.minimization.checks


def test_disabled_minimization_does_not_replay_mutations() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(503)

    with managed(handler) as (manager, _):
        result = manager.wait(manager.submit(data(max_crashes=1, minimize=False)).id)
        minimized = manager.get_crashes(result.id).crashes[0].minimization
        assert minimized.state == "skipped" and minimized.stop_reason == "disabled"
        assert minimized.best is None and minimized.checks == 0 and len(calls) == 1


def test_non_reproducible_crash_retains_original_but_does_not_fabricate_best() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500 if calls == 1 else 200)

    with managed(handler) as (manager, _):
        result = manager.wait(manager.submit(data(max_crashes=1)).id)
        crash = manager.get_crashes(result.id).crashes[0]
        assert crash.original.outcome == "crash" and crash.minimization.best is None
        assert crash.minimization.stop_reason == "not_reproduced" and calls == 2


@pytest.mark.parametrize("during_minimization", [False, True])
def test_target_unavailability_retains_final_attempt_and_best(during_minimization: bool) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if during_minimization and calls <= 2:
            return httpx.Response(500)
        raise httpx.ConnectError("offline", request=request)

    with managed(handler) as (manager, transports):
        result = manager.wait(
            manager.submit(data(max_unavailable=1 if during_minimization else 2)).id
        )
        assert result.status == "failed" and result.stop_reason == "target_unavailable"
        assert result.error is not None and result.error.code == "target_unavailable"
        assert result.last_result is not None and result.last_result.outcome == "network_error"
        assert result.last_result.request is not None and transports[0].closed
        if during_minimization:
            crash = manager.get_crashes(result.id).crashes[0]
            assert crash.minimization.stop_reason == "target_unavailable"
            assert crash.minimization.best is not None
            assert result.progress.cases_checked == 1 and calls == 3
        else:
            assert result.progress.cases_checked == result.progress.network_errors == calls == 2


def test_shutdown_cancels_minimization_between_checks_keeps_best_and_closes_client() -> None:
    entered, release = Event(), Event()
    calls = 0
    transports: list[TrackedTransport] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 3:
            entered.set()
            assert release.wait(4)
        return httpx.Response(500)

    def factory() -> TrackedTransport:
        transport = TrackedTransport(handler)
        transports.append(transport)
        return transport

    manager = JobManager(transport_factory=factory)
    manager.start()
    closer = Thread(target=manager.close)
    try:
        job = manager.submit(data())
        assert entered.wait(3)
        assert manager.get(job.id).progress.minimization_checks == 2
        assert manager.get_crashes(job.id).crashes[0].minimization.state == "running"
        closer.start()
        with manager._condition:
            assert manager._condition.wait_for(
                lambda: manager.get(job.id).status == "cancelling", timeout=3
            )
        assert not transports[0].closed
        release.set()
        closer.join(4)
        assert not closer.is_alive()
        result = manager.get(job.id)
        crash = manager.get_crashes(job.id).crashes[0]
        assert result.status == "cancelled" and result.stop_reason == "shutdown"
        assert crash.minimization.stop_reason == "cancelled" and crash.minimization.best is not None
        assert transports[0].closed and calls == 3
    finally:
        release.set()
        manager.close()
        if closer.ident is not None:
            closer.join(4)


def test_unshippable_path_mutation_is_counted_but_never_sent_or_classified_as_a_crash() -> None:
    spec = """openapi: 3.0.3
paths:
  /items/{id}:
    get:
      parameters:
        - {name: id, in: path, required: true, schema: {type: integer, minimum: 1}}
"""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    with managed(handler) as (manager, _):
        result = manager.wait(manager.submit(data(spec=spec)).id)
        assert result.stop_reason == "completed" and result.progress.unsendable == 1
        assert result.progress.crashes == 0
        assert len(calls) == result.progress.cases_checked - 1


def test_generation_failure_is_explicit_and_does_not_kill_the_worker() -> None:
    with managed(lambda request: httpx.Response(200)) as (manager, transports):
        bad = manager.submit(
            data(
                spec=SPEC.replace(
                    "type: integer, minimum: 1, maximum: 3", "type: string, pattern: x, minimum: 1"
                )
            )
        )
        failed = manager.wait(bad.id)
        assert failed.status == "failed" and failed.stop_reason == "generation_error"
        assert failed.error is not None and failed.error.code == "generation"
        assert transports[0].closed and failed.progress.checks == 0
        good = manager.wait(manager.submit(data(max_cases=1)).id)
        assert good.status == "completed"


def test_internal_transport_error_is_not_reported_as_an_api_crash() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("transport programming bug")

    with managed(handler) as (manager, _):
        result = manager.wait(manager.submit(data()).id)
        assert result.status == "failed" and result.stop_reason == "internal_error"
        assert result.error is not None and result.error.code == "internal"
        assert manager.get_crashes(result.id).total == 0


def test_diagnostics_are_bounded_explicit_and_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = OpenAPIParser().parse(SPEC)

    def parse(self: OpenAPIParser, raw: str | bytes) -> object:
        return replace(spec, warnings=tuple(f"{i}:" + "w" * 2000 for i in range(110)))

    monkeypatch.setattr(OpenAPIParser, "parse", parse)
    with managed(lambda request: httpx.Response(200)) as (manager, _):
        result = manager.wait(manager.submit(data(max_cases=1)).id)
        assert len(result.warnings) == 100 and result.warnings_truncated
        assert all(len(warning) <= 1024 for warning in result.warnings)


@pytest.mark.parametrize("location", ["query", "header", "cookie", "body"])
def test_empty_generation_preserves_base_warnings_without_sending(location: str) -> None:
    schema = {"type": "integer", "enum": ["abc"]}
    operation = (
        {"requestBody": {"content": {"application/json": {"schema": schema}}}}
        if location == "body"
        else {"parameters": [{"name": "q", "in": location, "schema": schema}]}
    )
    spec = json.dumps({"openapi": "3.0.3", "paths": {"/empty": {"get": operation}}})
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    with managed(handler) as (manager, transports):
        result = manager.wait(manager.submit(data(spec=spec)).id)
        assert result.status == "completed" and result.stop_reason == "completed"
        assert result.progress.checks == result.progress.cases_checked == 0 and not calls
        assert result.progress.endpoints_completed == 1 and result.last_result is None
        assert len(result.warnings) == 1 and not result.warnings_truncated
        warning = result.warnings[0]
        assert warning.startswith(f"GET /empty: {location} ") and "enum" in warning
        assert ("()" if location == "body" else "('q',)") in warning
        assert transports[0].closed


def test_empty_endpoint_warnings_survive_checks_of_the_next_endpoint() -> None:
    spec = """openapi: 3.0.3
paths:
  /empty:
    get:
      parameters:
        - {name: q, in: query, schema: {type: integer, enum: [abc]}}
  /active:
    get:
      parameters:
        - {name: n, in: query, required: true, schema: {type: integer}}
"""
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200)

    with managed(handler) as (manager, _):
        result = manager.wait(manager.submit(data(spec=spec)).id)
        assert result.status == "completed" and result.progress.endpoints_completed == 2
        assert paths and set(paths) == {"/active"}
        assert result.progress.cases_checked == len(paths)
        assert len(result.warnings) == 1 and result.warnings[0].startswith("GET /empty: query ")


def test_base_and_case_warnings_are_deduplicated_but_endpoint_scoped() -> None:
    parameters = [
        {"name": "q", "in": "query", "schema": {"type": "integer", "enum": ["abc"]}},
        {"name": "n", "in": "query", "required": True, "schema": {"type": "integer"}},
    ]
    spec = json.dumps(
        {
            "openapi": "3.0.3",
            "paths": {path: {"get": {"parameters": parameters}} for path in ("/one", "/two")},
        }
    )
    with managed(lambda request: httpx.Response(200)) as (manager, _):
        result = manager.wait(manager.submit(data(spec=spec)).id)
        assert result.progress.cases_checked > 2 and result.progress.endpoints_completed == 2
        assert len(result.warnings) == 2 and not result.warnings_truncated
        assert result.warnings[0].startswith("GET /one: query ('q',): ")
        assert result.warnings[1].startswith("GET /two: query ('q',): ")


def test_empty_generation_diagnostics_use_the_same_storage_budget() -> None:
    parameters = [
        {"name": f"q{i}", "in": "query", "schema": {"type": "integer", "enum": ["abc"]}}
        for i in range(105)
    ]
    spec = json.dumps(
        {"openapi": "3.0.3", "paths": {"/empty": {"get": {"parameters": parameters}}}}
    )
    with managed(lambda request: httpx.Response(200)) as (manager, _):
        result = manager.wait(manager.submit(data(spec=spec)).id)
        assert result.progress.checks == 0 and result.status == "completed"
        assert len(result.warnings) == 100 and result.warnings_truncated
        assert all(len(warning) <= 1024 for warning in result.warnings)


def test_concurrent_submit_reserves_capacity_while_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release = Event(), Event()
    original = OpenAPIParser.parse

    def parse(self: OpenAPIParser, raw: str | bytes) -> object:
        entered.set()
        assert release.wait(4)
        return original(self, raw)

    monkeypatch.setattr(OpenAPIParser, "parse", parse)
    with managed(lambda request: httpx.Response(200), max_jobs=1) as (manager, _):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(manager.submit, data(max_cases=1))
            try:
                assert entered.wait(3)
                with pytest.raises(JobCapacityError):
                    manager.submit(data())
            finally:
                release.set()
            manager.wait(future.result(timeout=4).id)


def test_failed_parse_releases_the_reserved_slot() -> None:
    with managed(lambda request: httpx.Response(200), max_jobs=1) as (manager, _):
        with pytest.raises(InvalidOpenAPISpecError):
            manager.submit(data(spec="openapi: 3.0.3"))
        assert manager.wait(manager.submit(data(max_cases=1)).id).status == "completed"


def test_reservation_becomes_a_stored_job_atomically(monkeypatch: pytest.MonkeyPatch) -> None:
    with managed(lambda request: httpx.Response(200), max_jobs=1) as (manager, _):
        notify = manager._condition.notify_all

        def assert_capacity() -> None:
            assert len(manager._jobs) + manager._reserved <= manager._max_jobs
            notify()

        monkeypatch.setattr(manager._condition, "notify_all", assert_capacity)
        result = manager.wait(manager.submit(data(max_cases=1)).id)
        assert result.status == "completed"


def test_manager_lifetime_and_unknown_jobs() -> None:
    manager = JobManager()
    with pytest.raises(JobManagerClosedError):
        manager.submit(data())
    with manager:
        with pytest.raises(JobManagerClosedError):
            manager.start()
        for operation in (manager.get, manager.get_crashes, manager.delete):
            with pytest.raises(JobNotFoundError):
                operation("missing")
    manager.close()
    with pytest.raises(JobManagerClosedError):
        manager.start()
    with pytest.raises(JobManagerClosedError):
        manager.submit(data())


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_invalid_job_capacity(limit: int) -> None:
    with pytest.raises(ValueError):
        JobManager(max_jobs=limit)
