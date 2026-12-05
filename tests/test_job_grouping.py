import socket
from base64 import b64decode
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from itertools import islice
from threading import Event, Thread

import httpx
import pytest

from rattle.exceptions import RequestGenerationError, RequestMinimizationError
from rattle.generation import RequestGenerator
from rattle.http_models import SendResult
from rattle.job_models import JobCreate, JobOptions
from rattle.jobs import JobManager
from rattle.minimization import RequestMinimizer
from rattle.models import EndpointSpec, HttpMethod
from rattle.openapi import OpenAPIParser
from rattle.requests import MutationCase, RequestData, RequestParameter

SPEC = """openapi: 3.0.3
paths:
  /items:
    get:
      parameters:
        - {name: q, in: query, required: true, schema: {type: integer, minimum: 1}}
"""


def data(**options: object) -> JobCreate:
    return JobCreate(
        spec=SPEC, base_url="http://api.test", options=JobOptions.model_validate(options)
    )


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Grouping tests must not connect to sockets")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


class TrackedTransport(httpx.MockTransport):
    closed = False

    def close(self) -> None:
        self.closed = True
        super().close()


@contextmanager
def managed(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Iterator[tuple[JobManager, list[TrackedTransport]]]:
    transports: list[TrackedTransport] = []

    def factory() -> TrackedTransport:
        transport = TrackedTransport(handler)
        transports.append(transport)
        return transport

    with JobManager(transport_factory=factory) as manager:
        yield manager, transports
    assert all(transport.closed for transport in transports)


def case(q: int, *, path: str = "/items", method: HttpMethod = "GET") -> MutationCase:
    return MutationCase(
        RequestData(method, path, (RequestParameter("q", "query", q, "form", True),)),
        "wrong_type",
        "query",
        ("q",),
    )


def ordered_cases(
    monkeypatch: pytest.MonkeyPatch, cases: Iterable[MutationCase]
) -> list[MutationCase]:
    consumed: list[MutationCase] = []

    def generate(
        self: RequestGenerator,
        endpoint: EndpointSpec,
        *,
        limit: int = 100,
        base: RequestData | None = None,
    ) -> Iterator[MutationCase]:
        for candidate in islice(cases, limit):
            consumed.append(candidate)
            yield candidate

    monkeypatch.setattr(RequestGenerator, "generate", generate)
    return consumed


@pytest.mark.parametrize("minimize", [False, True])
def test_repeats_share_first_snapshot_and_only_one_minimization(minimize: bool) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500, content=f"failure-{len(calls)}".encode())

    expected = len(list(RequestGenerator().generate(OpenAPIParser().parse(SPEC).endpoints[0])))
    assert expected > 2
    with managed(handler) as (manager, transports):
        submitted = manager.submit(
            data(minimize=minimize, max_crashes=2, max_minimization_checks=1)
        )
        done = manager.wait(submitted.id)
        assert done.status == "completed" and done.stop_reason == "completed"
        assert done.progress.cases_checked == done.progress.crashes == expected
        assert done.progress.crash_groups == 1 and submitted.progress.crash_groups == 0
        groups = manager.get_crashes(done.id)
        assert groups.total == len(groups.crashes) == 1
        group = groups.crashes[0]
        assert group.id == 1 and group.occurrences == expected
        assert group.original.response is not None
        assert b64decode(group.original.response.content_base64) == b"failure-1"
        assert done.progress.minimization_checks == group.minimization.checks == int(minimize)
        assert done.progress.checks == len(calls) == expected + int(minimize)
        if minimize:
            best = group.minimization.best
            assert best is not None and best.response is not None
            assert b64decode(best.response.content_base64) == b"failure-2"
        else:
            assert group.minimization.state == "skipped" and group.minimization.best is None
        assert transports[0].closed


def test_unreproduced_first_crash_is_not_retried_or_replaced_by_repeats() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503 if calls == 2 else 500, content=str(calls).encode())

    with managed(handler) as (manager, _):
        done = manager.wait(manager.submit(data(max_crashes=2)).id)
        group = manager.get_crashes(done.id).crashes[0]
        assert done.stop_reason == "completed" and done.progress.crashes > 1
        assert done.progress.crash_groups == 1 and group.occurrences == done.progress.crashes
        assert (
            group.minimization.stop_reason == "not_reproduced" and group.minimization.best is None
        )
        assert done.progress.minimization_checks == group.minimization.checks == 1
        assert calls == done.progress.crashes + 1
        assert group.original.response is not None
        assert b64decode(group.original.response.content_base64) == b"1"


def test_failed_minimization_is_not_restarted_for_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    def fail(
        self: RequestMinimizer,
        initial: SendResult,
        send: Callable[[MutationCase], SendResult],
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        nonlocal attempts
        attempts += 1
        raise RequestMinimizationError("cannot minimize this request")

    monkeypatch.setattr(RequestMinimizer, "minimize", fail)
    with managed(lambda request: httpx.Response(500)) as (manager, _):
        done = manager.wait(manager.submit(data(max_crashes=2)).id)
        group = manager.get_crashes(done.id).crashes[0]
        assert done.status == "completed" and done.progress.crashes > 1
        assert attempts == done.progress.crash_groups == 1
        assert group.occurrences == done.progress.crashes
        assert group.minimization.state == "failed" and group.minimization.error is not None
        assert group.minimization.best is None and done.progress.minimization_checks == 0


def test_group_limit_counts_distinct_statuses_and_stops_without_consuming_extra_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    consumed = ordered_cases(monkeypatch, [case(i) for i in range(4)])
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(503 if request.url.params["q"] == "2" else 500)

    with managed(handler) as (manager, _):
        done = manager.wait(manager.submit(data(max_crashes=2, minimize=False)).id)
        groups = manager.get_crashes(done.id)
        assert done.stop_reason == "crash_limit"
        assert (
            done.progress.crashes == done.progress.cases_checked == len(consumed) == len(calls) == 3
        )
        assert done.progress.crash_groups == groups.total == 2
        assert [group.id for group in groups.crashes] == [1, 2]
        assert [group.occurrences for group in groups.crashes] == [2, 1]
        assert [
            group.original.response.status_code
            for group in groups.crashes
            if group.original.response
        ] == [500, 503]


@pytest.mark.parametrize("max_cases", [1, 2, 5, 1000])
def test_duplicate_stream_is_still_bounded_by_global_case_limit(
    monkeypatch: pytest.MonkeyPatch, max_cases: int
) -> None:
    consumed = ordered_cases(monkeypatch, (case(i) for i in range(max_cases + 1)))
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    with managed(handler) as (manager, _):
        done = manager.wait(
            manager.submit(data(max_cases=max_cases, max_crashes=2, minimize=False)).id
        )
        assert done.stop_reason == "case_limit"
        assert (
            done.progress.cases_checked
            == done.progress.crashes
            == calls
            == len(consumed)
            == max_cases
        )
        assert done.progress.crash_groups == 1
        assert manager.get_crashes(done.id).crashes[0].occurrences == max_cases
        stored = manager._jobs[done.id]
        assert len(stored.crashes) == len(stored.crash_indices) == 1


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("/items/broken", "/items/"),
        ("/items/a%2Fb", "/items/a/b"),
        ("/items/a%2fb", "/items/a%2Fb"),
        ("/items/%7Euser", "/items/~user"),
        ("/items/%3Fq=1", "/items/"),
    ],
)
def test_same_500_on_different_encoded_routes_stays_in_separate_groups(
    monkeypatch: pytest.MonkeyPatch, left: str, right: str
) -> None:
    consumed = ordered_cases(
        monkeypatch, [case(1, path=left), case(2, path=left), case(3, path=right)]
    )
    with managed(lambda request: httpx.Response(500)) as (manager, _):
        done = manager.wait(manager.submit(data(max_crashes=3, minimize=False)).id)
        groups = manager.get_crashes(done.id)
        assert done.stop_reason == "completed" and len(consumed) == 3
        assert done.progress.crash_groups == groups.total == 2
        assert [group.occurrences for group in groups.crashes] == [2, 1]
        urls = [group.original.request.url for group in groups.crashes if group.original.request]
        assert urls == ["http://api.test" + left + "?q=1", "http://api.test" + right + "?q=3"]


def test_same_path_and_status_with_different_methods_stays_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ordered_cases(monkeypatch, [case(1), case(2, method="POST"), case(3)])
    with managed(lambda request: httpx.Response(500)) as (manager, _):
        done = manager.wait(manager.submit(data(minimize=False)).id)
        groups = manager.get_crashes(done.id)
        assert done.progress.crash_groups == groups.total == 2
        assert [group.occurrences for group in groups.crashes] == [2, 1]
        assert [
            group.original.request.method for group in groups.crashes if group.original.request
        ] == ["GET", "POST"]


def test_counters_group_registry_and_occurrences_are_published_atomically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with managed(lambda request: httpx.Response(500)) as (manager, _):
        notify = manager._condition.notify_all

        def assert_consistent() -> None:
            for job in manager._jobs.values():
                assert job.view.progress.crashes == sum(group.occurrences for group in job.crashes)
                assert job.view.progress.crash_groups == len(job.crash_indices) == len(job.crashes)
                assert len(job.crashes) <= job.target.options.max_crashes
            notify()

        monkeypatch.setattr(manager._condition, "notify_all", assert_consistent)
        done = manager.wait(manager.submit(data(max_crashes=2, max_minimization_checks=2)).id)
        assert done.status == "completed" and done.progress.crashes > 1
        assert done.progress.crash_groups == 1


def test_groups_are_job_local_and_snapshots_do_not_share_mutable_views() -> None:
    with managed(lambda request: httpx.Response(500)) as (manager, _):
        one = manager.wait(manager.submit(data(max_crashes=2, max_minimization_checks=1)).id)
        first = manager.get_crashes(one.id)
        two = manager.wait(manager.submit(data(max_crashes=2, max_minimization_checks=1)).id)
        second = manager.get_crashes(two.id)
        assert first.crashes[0].id == second.crashes[0].id == 1
        assert one.progress.minimization_checks == two.progress.minimization_checks == 1
        assert first.crashes[0] == second.crashes[0]
        assert first.crashes[0] is not second.crashes[0]
        assert first.crashes[0].original is not second.crashes[0].original
        changed = first.crashes[0].model_copy(update={"occurrences": 999})
        assert changed.occurrences == 999
        assert manager.get_crashes(one.id) == first
        assert manager.get_crashes(two.id) == second
        manager.delete(one.id)
        assert manager.get_crashes(two.id) == second


def test_network_stop_after_repeats_keeps_groups_and_last_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    consumed = ordered_cases(monkeypatch, [case(i) for i in range(4)])
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(500)

    with managed(handler) as (manager, transports):
        done = manager.wait(manager.submit(data(minimize=False, max_unavailable=1)).id)
        assert done.status == "failed" and done.stop_reason == "target_unavailable"
        assert done.progress.crashes == 2 and done.progress.crash_groups == 1
        assert done.progress.network_errors == 1 and len(consumed) == 3
        assert manager.get_crashes(done.id).crashes[0].occurrences == 2
        assert done.last_result is not None and done.last_result.outcome == "network_error"
        assert transports[0].closed


def test_generation_error_after_repeats_preserves_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    def generate(
        self: RequestGenerator,
        endpoint: EndpointSpec,
        *,
        limit: int = 100,
        base: RequestData | None = None,
    ) -> Iterator[MutationCase]:
        yield case(1)
        yield case(2)
        raise RequestGenerationError("cannot continue")

    monkeypatch.setattr(RequestGenerator, "generate", generate)
    with managed(lambda request: httpx.Response(500)) as (manager, _):
        done = manager.wait(manager.submit(data(minimize=False)).id)
        assert done.status == "failed" and done.stop_reason == "generation_error"
        assert done.progress.crashes == 2 and done.progress.crash_groups == 1
        assert manager.get_crashes(done.id).crashes[0].occurrences == 2


def test_shutdown_during_a_duplicate_keeps_first_minimization_and_counts_the_result() -> None:
    entered, release = Event(), Event()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 3:
            entered.set()
            assert release.wait(4)
        return httpx.Response(500, content=str(calls).encode())

    with managed(handler) as (manager, transports):
        closer = Thread(target=manager.close)
        try:
            submitted = manager.submit(data(max_crashes=2, max_minimization_checks=1))
            assert entered.wait(3)
            before = manager.get_crashes(submitted.id).crashes[0]
            closer.start()
            with manager._condition:
                assert manager._condition.wait_for(lambda: manager._closed, timeout=3)
            assert manager.get(submitted.id).status == "cancelling" and not transports[0].closed
            release.set()
            closer.join(4)
            assert not closer.is_alive()
            done = manager.get(submitted.id)
            after = manager.get_crashes(submitted.id).crashes[0]
            assert done.status == "cancelled" and done.stop_reason == "shutdown"
            assert done.progress.crashes == after.occurrences == 2
            assert done.progress.crash_groups == 1 and done.progress.minimization_checks == 1
            assert after.original == before.original and after.minimization == before.minimization
            assert calls == 3 and transports[0].closed
        finally:
            release.set()
            if closer.ident is not None:
                closer.join(4)


@pytest.mark.parametrize("max_crashes", [1, 2, 20])
def test_distinct_group_registry_never_exceeds_the_configured_cap(
    monkeypatch: pytest.MonkeyPatch, max_crashes: int
) -> None:
    consumed = ordered_cases(
        monkeypatch,
        (case(q, path=f"/items/{i}") for i in range(max_crashes + 1) for q in (1, 2)),
    )
    with managed(lambda request: httpx.Response(500)) as (manager, _):
        done = manager.wait(manager.submit(data(max_crashes=max_crashes, minimize=False)).id)
        groups = manager.get_crashes(done.id)
        assert done.stop_reason == "crash_limit"
        assert len(consumed) == done.progress.crashes == 2 * max_crashes - 1
        assert done.progress.crash_groups == groups.total == max_crashes
        assert [group.occurrences for group in groups.crashes] == [2] * (max_crashes - 1) + [1]
        assert len(manager._jobs[done.id].crash_indices) == max_crashes
