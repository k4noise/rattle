import json
import socket
from base64 import b64decode
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from threading import Event

import httpcore
import httpx
import pytest
from fastapi.testclient import TestClient

from rattle._http_transport import EOFTrackingTransport, SocketOption
from rattle.api import create_app
from rattle.jobs import JobManager

SPEC = """openapi: 3.0.3
paths:
  /items:
    get:
      parameters:
        - {name: q, in: query, required: true, schema: {type: integer, minimum: 1}}
"""


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Grouping API tests must not connect to sockets")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


@contextmanager
def api(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Iterator[tuple[TestClient, JobManager]]:
    manager = JobManager(transport_factory=lambda: httpx.MockTransport(handler))
    with TestClient(create_app(manager_factory=lambda: manager)) as client:
        yield client, manager


def payload(*, spec: str = SPEC, **options: object) -> dict[str, object]:
    return {"spec": spec, "base_url": "http://api.test", "options": options}


@pytest.mark.parametrize("minimize", [False, True])
def test_rest_groups_query_header_cookie_and_body_variants_with_first_snapshots(
    minimize: bool,
) -> None:
    spec = """openapi: 3.0.3
paths:
  /items:
    post:
      parameters:
        - {name: q, in: query, required: true, schema: {type: integer, minimum: 1}}
        - {name: X-Value, in: header, required: true, schema: {type: integer}}
        - {name: c, in: cookie, required: true, schema: {type: integer}}
      requestBody:
        required: true
        content:
          application/json:
            schema:
              type: object
              properties: {value: {type: integer}, note: {type: string}}
"""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500, content=b"\x00\xff" + str(len(calls)).encode())

    with api(handler) as (client, manager):
        submitted = client.post("/jobs", json=payload(spec=spec, max_crashes=2, minimize=minimize))
        assert submitted.status_code == 202
        assert submitted.json()["progress"]["crash_groups"] == 0
        location = submitted.headers["location"]
        job_id = submitted.json()["id"]
        manager.wait(job_id)
        status = client.get(location).json()
        progress = status["progress"]
        assert status["status"] == status["stop_reason"] == "completed"
        groups = client.get(location + "/crashes").json()
        assert groups["total"] == progress["crash_groups"] == len(groups["crashes"]) == 1
        group = groups["crashes"][0]
        assert progress["crashes"] == group["occurrences"] > 3
        assert set(group) == {"id", "occurrences", "original", "minimization"}
        assert group["id"] == 1
        assert b64decode(group["original"]["response"]["content_base64"]) == b"\x00\xff1"
        assert group["original"]["mutation"] == {
            "kind": "missing_required",
            "location": "query",
            "path": ["q"],
        }
        assert progress["minimization_checks"] == group["minimization"]["checks"]
        assert len(calls) == progress["crashes"] + progress["minimization_checks"]
        assert progress["checks"] == progress["cases_checked"] + progress["minimization_checks"]
        if minimize:
            best = group["minimization"]["best"]
            assert best is not None and best["request"]["content_base64"] is None
            assert best["mutation"] == group["original"]["mutation"]
            assert group["original"]["request"]["content_base64"] is not None
            assert progress["minimization_checks"] > 1
        else:
            assert group["minimization"]["state"] == "skipped"
            assert group["minimization"]["best"] is None
            assert progress["minimization_checks"] == 0
        assert client.get(location + "/crashes").json() == groups
        assert client.delete(location).status_code == 204
        assert client.get(location + "/crashes").status_code == 404


@pytest.mark.parametrize("limit", [2, 3])
def test_rest_separates_occurrences_and_groups_and_applies_the_right_limit(limit: int) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500 if calls <= 2 else 503)

    with api(handler) as (client, manager):
        created = client.post("/jobs", json=payload(max_cases=limit, max_crashes=2, minimize=False))
        job_id = created.json()["id"]
        manager.wait(job_id)
        status = client.get(f"/jobs/{job_id}").json()
        groups = client.get(f"/jobs/{job_id}/crashes").json()
        assert calls == status["progress"]["crashes"] == limit
        assert status["progress"]["crash_groups"] == groups["total"] == limit - 1
        assert [group["occurrences"] for group in groups["crashes"]] == (
            [2] if limit == 2 else [2, 1]
        )
        assert status["stop_reason"] == ("case_limit" if limit == 2 else "crash_limit")


def test_rest_group_identity_uses_actual_path_values_not_the_openapi_template() -> None:
    spec = SPEC.replace("/items:", "/items/{id}:").replace(
        "parameters:",
        "parameters:\n        - {name: id, in: path, required: true, "
        "schema: {type: string, enum: [broken]}}",
    )
    paths: set[bytes] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        paths.add(request.url.raw_path.split(b"?", 1)[0])
        return httpx.Response(500)

    with api(handler) as (client, manager):
        created = client.post("/jobs", json=payload(spec=spec, minimize=False))
        job_id = created.json()["id"]
        done = manager.wait(job_id)
        groups = client.get(f"/jobs/{job_id}/crashes").json()
        assert done.stop_reason == "completed" and done.progress.unsendable == 1
        assert done.progress.crash_groups == groups["total"] == len(paths) >= 2
        assert b"/items/broken" in paths and b"/items/" in paths
        assert sum(group["occurrences"] for group in groups["crashes"]) == done.progress.crashes


def test_live_rest_group_snapshots_keep_first_minimization_while_duplicate_is_cancelled() -> None:
    third, fourth, release_third, release_fourth = Event(), Event(), Event(), Event()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 3:
            third.set()
            assert release_third.wait(4)
        if calls == 4:
            fourth.set()
            assert release_fourth.wait(4)
        return httpx.Response(500, content=str(calls).encode())

    with api(handler) as (client, manager):
        try:
            created = client.post("/jobs", json=payload(max_crashes=2, max_minimization_checks=1))
            job_id = created.json()["id"]
            location = created.headers["location"]
            assert third.wait(3)
            first = client.get(location + "/crashes").json()["crashes"][0]
            assert first["occurrences"] == 1 and first["minimization"]["checks"] == 1
            release_third.set()
            assert fourth.wait(3)
            status = client.get(location).json()
            second = client.get(location + "/crashes").json()["crashes"][0]
            assert status["status"] == "running"
            assert status["progress"]["crashes"] == second["occurrences"] == 2
            assert status["progress"]["crash_groups"] == 1
            assert second["original"] == first["original"]
            assert second["minimization"] == first["minimization"]
            pending = client.delete(location)
            assert pending.status_code == 202 and pending.json()["status"] == "cancelling"
            assert client.get(location + "/crashes").json()["crashes"][0] == second
            release_fourth.set()
            with manager._condition:
                assert manager._condition.wait_for(lambda: job_id not in manager._jobs, timeout=3)
            assert client.get(location).status_code == 404 and calls == 4
        finally:
            release_third.set()
            release_fourth.set()


class BodyStream(httpcore.MockStream):
    def __init__(self, wire: bytes, *, read_error: bool = False) -> None:
        super().__init__([wire])
        self.read_error = read_error
        self.reads = 0
        self.closed = False
        self.writes: list[bytes] = []

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        self.reads += 1
        if self.read_error and self.reads == 2:
            raise httpcore.ReadError("reset during response body")
        return super().read(max_bytes, timeout=timeout)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.writes.append(buffer)
        super().write(buffer, timeout=timeout)

    def close(self) -> None:
        self.closed = True
        super().close()


class BodyBackend(httpcore.NetworkBackend):
    def __init__(self, streams: list[BodyStream]) -> None:
        self.pending = deque(streams)
        self.streams = streams

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.NetworkStream:
        assert self.pending, "Unexpected request, probe or replay"
        return self.pending.popleft()


def wire(status: int, *, partial: bool = False) -> bytes:
    return (
        f"HTTP/1.1 {status} Response\r\nContent-Length: {10 if partial else 3}\r\n"
        "Connection: close\r\n\r\nabc"
    ).encode()


def test_real_httpcore_body_interruptions_group_by_kind_and_status_with_explicit_probes() -> None:
    outcomes = [
        (200, "eof"),
        (200, "eof"),
        (200, "read"),
        (201, "eof"),
        (201, "read"),
        (500, "complete"),
        (500, "eof"),
        (503, "complete"),
    ]
    streams: list[BodyStream] = []
    for status, kind in outcomes:
        streams.append(
            BodyStream(wire(status, partial=kind != "complete"), read_error=kind == "read")
        )
        if status < 500:
            streams.append(BodyStream(wire(200)))  # Только явно настроенный безопасный GET.
    backend = BodyBackend(streams)
    spec = json.dumps(
        {
            "openapi": "3.0.3",
            "paths": {
                "/items": {
                    "get": {
                        "parameters": [
                            {
                                "name": f"q{i}",
                                "in": "query",
                                "required": True,
                                "schema": {"type": "integer", "minimum": 1, "maximum": 3},
                            }
                            for i in range(3)
                        ]
                    }
                }
            },
        }
    )
    manager = JobManager(transport_factory=lambda: EOFTrackingTransport(network_backend=backend))
    with TestClient(create_app(manager_factory=lambda: manager)) as client:
        created = client.post(
            "/jobs",
            json={
                **payload(spec=spec, max_cases=8, minimize=False),
                "availability_url": "http://api.test/ready",
            },
        )
        assert created.status_code == 202
        job_id = created.json()["id"]
        done = manager.wait(job_id)
        assert done.stop_reason == "case_limit" and done.progress.checks == 8
        assert done.progress.crashes == 8 and done.progress.crash_groups == 6
        assert done.progress.minimization_checks == 0
        groups = client.get(f"/jobs/{job_id}/crashes").json()
        assert groups["total"] == 6
        assert [group["occurrences"] for group in groups["crashes"]] == [2, 1, 1, 1, 2, 1]
        originals = [group["original"] for group in groups["crashes"]]
        assert [original["response"]["status_code"] for original in originals] == [
            200,
            200,
            201,
            201,
            500,
            503,
        ]
        assert [original["error"]["kind"] for original in originals[:4]] == [
            "protocol",
            "response",
            "protocol",
            "response",
        ]
        assert all(original["availability"]["available"] for original in originals[:4])
        assert all(
            b64decode(original["response"]["content_base64"]) == b"abc" for original in originals
        )
        assert originals[4]["response"]["complete"] and originals[4]["error"] is None
    assert not backend.pending and all(stream.closed for stream in streams)
    first_lines = [stream.writes[0].split(b"\r\n", 1)[0] for stream in streams]
    assert sum(line == b"GET /ready HTTP/1.1" for line in first_lines) == 5


@pytest.mark.parametrize("failed_probe", [False, True])
def test_unconfirmed_eof_does_not_join_an_existing_http_status_group(failed_probe: bool) -> None:
    streams = [BodyStream(wire(500)), BodyStream(wire(200, partial=True))]
    if failed_probe:
        streams.append(BodyStream(b""))
    backend = BodyBackend(streams)
    manager = JobManager(transport_factory=lambda: EOFTrackingTransport(network_backend=backend))
    with TestClient(create_app(manager_factory=lambda: manager)) as client:
        body = payload(max_cases=2, minimize=False)
        if failed_probe:
            body["availability_url"] = "http://api.test/ready"
        created = client.post("/jobs", json=body)
        job_id = created.json()["id"]
        done = manager.wait(job_id)
        groups = client.get(f"/jobs/{job_id}/crashes").json()
        assert done.progress.crashes == done.progress.crash_groups == groups["total"] == 1
        assert groups["crashes"][0]["occurrences"] == 1 and done.progress.network_errors == 1
    assert not backend.pending


def test_swagger_documents_groups_repetitions_and_budget_semantics() -> None:
    with api(lambda request: httpx.Response(200)) as (client, _):
        schema = client.get("/openapi.json").json()
        models = schema["components"]["schemas"]
        assert "групп" in models["JobOptions"]["properties"]["max_crashes"]["description"]
        assert models["JobProgress"]["properties"]["crash_groups"]["default"] == 0
        assert "повторы" in models["JobProgress"]["properties"]["crashes"]["description"]
        assert models["CrashView"]["properties"]["occurrences"]["default"] == 1
        assert "первое" in models["CrashView"]["properties"]["occurrences"]["description"]
        assert "не сумма" in models["CrashList"]["properties"]["total"]["description"]
        assert "не доказывает" in schema["paths"]["/jobs/{job_id}/crashes"]["get"]["description"]
