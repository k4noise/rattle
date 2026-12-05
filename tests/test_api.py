import asyncio
import json
from base64 import b64decode
from collections import deque
from collections.abc import Iterable
from threading import Event, Thread

import httpcore
import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send
from support import SPEC, api, payload

from rattle._api_body import JobBodyLimitMiddleware
from rattle._http_transport import EOFTrackingTransport, SocketOption
from rattle.api import create_app
from rattle.jobs import JobManager

pytestmark = pytest.mark.usefixtures("no_network")


def test_job_lifecycle() -> None:
    with api() as (client, manager, transports):
        response = client.post("/jobs", json=payload(max_cases=1))
        assert response.status_code == 202
        job_id = response.json()["id"]
        assert response.headers["location"] == f"/jobs/{job_id}"
        assert response.json()["status"] == "queued"
        manager.wait(job_id)
        status = client.get(response.headers["location"])
        assert status.status_code == 200 and status.json()["status"] == "completed"
        assert status.json()["stop_reason"] == "case_limit"
        assert status.json()["progress"]["cases_checked"] == 1
        assert transports[0].closed
        assert client.get(f"/jobs/{job_id}/crashes").json() == {
            "job_id": job_id,
            "total": 0,
            "crashes": [],
        }
        deleted = client.delete(f"/jobs/{job_id}")
        assert deleted.status_code == 204 and deleted.content == b""
        assert client.get(f"/jobs/{job_id}").status_code == 404
        assert client.get(f"/jobs/{job_id}/crashes").status_code == 404
        assert client.delete(f"/jobs/{job_id}").status_code == 404


def test_base_warning_in_status() -> None:
    spec = SPEC.replace("required: true", "required: false").replace(
        "type: integer, minimum: 1", "type: integer, enum: [abc]"
    )
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    with api(handler) as (client, manager, transports):
        response = client.post("/jobs", json={**payload(), "spec": spec})
        assert response.status_code == 202
        job_id = response.json()["id"]
        manager.wait(job_id)
        result = client.get(f"/jobs/{job_id}").json()
        assert result["status"] == result["stop_reason"] == "completed"
        assert result["progress"]["checks"] == result["progress"]["cases_checked"] == 0
        assert not calls and transports[0].closed and result["last_result"] is None
        assert len(result["warnings"]) == 1 and not result["warnings_truncated"]
        assert result["warnings"][0].startswith("GET /items: query ('q',): ")
        assert "enum" in result["warnings"][0]


def test_manager_only_inside_lifespan() -> None:
    created: list[JobManager] = []

    def factory() -> JobManager:
        manager = JobManager()
        created.append(manager)
        return manager

    application = create_app(manager_factory=factory)
    assert not created
    client = TestClient(application)
    assert client.get("/jobs/missing").status_code == 503
    assert client.post("/jobs", json=payload()).status_code == 503
    with client:
        assert len(created) == 1
        assert client.get("/jobs/missing").status_code == 404
    assert client.get("/jobs/missing").status_code == 503


def test_swagger_limits_and_routes() -> None:
    with api() as (client, _, _):
        assert "SwaggerUIBundle" in client.get("/docs").text
        schema = client.get("/openapi.json").json()
        assert schema["paths"]["/jobs"]["post"]["responses"]["202"]
        assert schema["paths"]["/jobs/{job_id}"]["delete"]["responses"]["204"]
        assert schema["paths"]["/jobs/{job_id}/crashes"]["get"]
        assert (
            schema["components"]["schemas"]["JobCreate"]["properties"]["spec"]["type"] == "string"
        )
        assert (
            schema["components"]["schemas"]["JobOptions"]["properties"]["max_crashes"]["maximum"]
            == 20
        )
        assert "cancelled" in json.dumps(schema["components"]["schemas"]["MinimizationView"])


@pytest.mark.parametrize(
    "changes",
    [
        {"spec": {}},
        {"spec": " "},
        {"spec": "bad spec"},
        {"spec": '{"openapi":"3.0.3","paths":{},"paths":{}}'},
        {"spec": "openapi: 3.0.3\npaths: {}\npaths: {}"},
        {"base_url": "file:///etc/passwd"},
        {"availability_url": "http://other.test/ready"},
        {"options": {"max_cases": True}},
        {"options": {"max_cases": "1"}},
        {"options": {"timeout": 0}},
        {"options": {"parallelism": 20}},
        {"typo": True},
    ],
)
def test_invalid_input(
    changes: dict[str, object],
) -> None:
    with api() as (client, _, transports):
        response = client.post("/jobs", json={**payload(), **changes})
        assert response.status_code == 422
        assert transports == []
        assert "input" not in response.json().get("detail", [])


def test_validation_error_hides_input() -> None:
    with api() as (client, _, _):
        response = client.post(
            "/jobs",
            json={
                **payload(),
                "spec": SPEC + "\n# do-not-echo-me",
                "base_url": "http://user:secret@api.test",
            },
        )
        assert response.status_code == 422
        assert "do-not-echo-me" not in response.text and "secret" not in response.text
        invalid_float = client.post(
            "/jobs",
            content='{"spec":"x","base_url":"http://api.test","options":{"timeout":NaN}}',
            headers={"content-type": "application/json"},
        )
        assert invalid_float.status_code == 422


@pytest.mark.parametrize(
    "media", ["", "text/plain", "application/x-www-form-urlencoded", "multipart/form-data"]
)
def test_requires_json(media: str) -> None:
    with api() as (client, _, transports):
        response = client.post(
            "/jobs", content=json.dumps(payload()), headers={"content-type": media}
        )
        assert response.status_code == 415 and not transports


def test_json_suffix_and_charset() -> None:
    with api() as (client, manager, _):
        response = client.post(
            "/jobs",
            content=json.dumps(payload(max_cases=1)),
            headers={"content-type": "application/vnd.rattle+json; charset=utf-8"},
        )
        assert response.status_code == 202
        manager.wait(response.json()["id"])


@pytest.mark.parametrize("length", [None, "1", "1000000"])
def test_body_size_before_parsing(
    length: str | None,
) -> None:
    with api(max_body_bytes=512) as (client, _, transports):
        headers = {} if length is None else {"content-length": length}
        response = client.post("/jobs", json={**payload(), "spec": "x" * 1000}, headers=headers)
        assert response.status_code == 413 and not transports


@pytest.mark.parametrize("length", ["-1", "bad", "1, 1"])
def test_invalid_content_length(length: str) -> None:
    with api() as (client, _, _):
        assert (
            client.post("/jobs", json=payload(), headers={"content-length": length}).status_code
            == 400
        )


def test_streaming_body_limit() -> None:
    events = deque(
        [
            {"type": "http.request", "body": b"x" * 6, "more_body": True},
            {"type": "http.request", "body": b"y" * 6, "more_body": True},
            {"type": "http.request", "body": b"never read", "more_body": False},
        ]
    )
    sent: list[Message] = []

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        raise AssertionError("Oversized body reached the application")

    async def run() -> None:
        async def receive() -> Message:
            return events.popleft()

        async def send(message: Message) -> None:
            sent.append(message)

        scope: Scope = {
            "type": "http",
            "method": "POST",
            "path": "/jobs",
            "headers": [(b"content-type", b"application/json")],
        }
        await JobBodyLimitMiddleware(downstream, max_body_bytes=10)(scope, receive, send)

    asyncio.run(run())
    assert sent[0]["status"] == 413 and len(events) == 1


def test_delete_running_job() -> None:
    entered, release = Event(), Event()
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        entered.set()
        assert release.wait(4)
        return httpx.Response(200)

    with api(handler, max_jobs=1) as (client, manager, transports):
        try:
            job_id = client.post("/jobs", json=payload()).json()["id"]
            assert entered.wait(3)
            assert client.get(f"/jobs/{job_id}").json()["status"] == "running"
            response = client.delete(f"/jobs/{job_id}")
            assert response.status_code == 202 and response.json()["status"] == "cancelling"
            assert client.delete(f"/jobs/{job_id}").status_code == 202
            assert client.get(f"/jobs/{job_id}").json()["status"] == "cancelling"
            assert client.post("/jobs", json=payload()).status_code == 409
            assert not transports[0].closed
            release.set()
            with manager._condition:
                assert manager._condition.wait_for(lambda: job_id not in manager._jobs, timeout=3)
            assert transports[0].closed and len(calls) == 1
            assert client.get(f"/jobs/{job_id}").status_code == 404
            next_job = client.post("/jobs", json=payload(max_cases=1))
            assert next_job.status_code == 202
            manager.wait(next_job.json()["id"])
        finally:
            release.set()


def test_delete_and_shutdown_wait_for_stream() -> None:
    first_read, second_read, closed = Event(), Event(), Event()
    release_first, release_second = Event(), Event()
    read_timeouts: list[float | None] = []
    connections: list[str] = []

    class GatedStream(httpcore.MockStream):
        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            read_timeouts.append(timeout)
            if len(read_timeouts) == 2:
                first_read.set()
                assert release_first.wait(4)
            elif len(read_timeouts) == 3:
                second_read.set()
                assert release_second.wait(4)
            return super().read(max_bytes, timeout=timeout)

        def close(self) -> None:
            super().close()
            closed.set()

    stream = GatedStream(
        [b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n", b"a", b"b"]
    )

    class Backend(httpcore.NetworkBackend):
        def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Iterable[SocketOption] | None = None,
        ) -> httpcore.NetworkStream:
            connections.append(host)
            assert len(connections) == 1, "Cancellation must prevent the next check"
            return stream

    manager = JobManager(
        max_jobs=1, transport_factory=lambda: EOFTrackingTransport(network_backend=Backend())
    )
    closer = Thread(target=manager.close)
    with TestClient(create_app(manager_factory=lambda: manager)) as client:
        try:
            job_id = client.post("/jobs", json=payload(timeout=0.15)).json()["id"]
            assert first_read.wait(3)
            assert client.delete(f"/jobs/{job_id}").status_code == 202
            assert not closed.is_set()
            release_first.set()
            assert second_read.wait(3)
            pending = client.get(f"/jobs/{job_id}").json()
            assert pending["status"] == "cancelling"
            assert pending["progress"]["checks"] == 1
            assert pending["progress"]["cases_checked"] == 0
            assert read_timeouts == [0.15, 0.15, 0.15]
            assert client.post("/jobs", json=payload()).status_code == 409
            closer.start()
            with manager._condition:
                assert manager._condition.wait_for(lambda: manager._closed, timeout=3)
            assert closer.is_alive() and not closed.is_set()
            release_second.set()
            closer.join(4)
            assert not closer.is_alive() and closed.is_set()
            assert len(connections) == 1
            assert client.get(f"/jobs/{job_id}").status_code == 404
        finally:
            release_first.set()
            release_second.set()
            if closer.ident is not None:
                closer.join(4)


def test_delete_queued_job() -> None:
    entered, release = Event(), Event()
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        entered.set()
        assert release.wait(4)
        return httpx.Response(200)

    with api(handler) as (client, manager, _):
        try:
            first = client.post("/jobs", json=payload(max_cases=1)).json()["id"]
            assert entered.wait(3)
            queued = client.post(
                "/jobs", json={**payload(), "base_url": "http://api.test/other"}
            ).json()["id"]
            assert client.get(f"/jobs/{queued}").json()["status"] == "queued"
            assert client.delete(f"/jobs/{queued}").status_code == 204
            release.set()
            manager.wait(first)
            assert paths == ["/items"]
        finally:
            release.set()


def test_crash_keeps_raw_bytes() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(500, content=b"\xfffailure")

    spec = SPEC.replace("/items:", "/items/{id}:").replace(
        "parameters:",
        "parameters:\n        - {name: id, in: path, required: true, "
        "schema: {type: string, enum: [broken]}}",
    )
    with api(handler) as (client, manager, _):
        job_id = client.post("/jobs", json={**payload(max_crashes=1), "spec": spec}).json()["id"]
        manager.wait(job_id)
        records = client.get(f"/jobs/{job_id}/crashes").json()
        assert records["total"] == 1
        crash = records["crashes"][0]
        best = crash["minimization"]["best"]
        assert best is not None and b64decode(best["response"]["content_base64"]) == b"\xfffailure"
        assert all(path == paths[0] for path in paths)
        assert (
            best["request"]["url"].split("?", 1)[0]
            == crash["original"]["request"]["url"].split("?", 1)[0]
        )
        assert best["mutation"] == crash["original"]["mutation"]


class MemoryBackend(httpcore.NetworkBackend):
    def __init__(self) -> None:
        eof = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\nConnection: close\r\n\r\nabc"
        ready = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
        self.replies = deque([eof, ready] * 2)

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.NetworkStream:
        assert self.replies
        return httpcore.MockStream([self.replies.popleft()])


def test_eof_crash_with_probe() -> None:
    backend = MemoryBackend()
    manager = JobManager(transport_factory=lambda: EOFTrackingTransport(network_backend=backend))
    application = create_app(manager_factory=lambda: manager)
    with TestClient(application) as client:
        response = client.post(
            "/jobs", json={**payload(max_crashes=1), "availability_url": "http://api.test/ready"}
        )
        assert response.status_code == 202
        job_id = response.json()["id"]
        done = manager.wait(job_id)
        assert done.progress.checks == 2 and done.progress.minimization_checks == 1
        record = client.get(f"/jobs/{job_id}/crashes").json()["crashes"][0]
        for result in (record["original"], record["minimization"]["best"]):
            assert result["outcome"] == "crash" and result["error"]["kind"] == "protocol"
            assert result["response"]["peer_eof"] and not result["response"]["complete"]
            assert b64decode(result["response"]["content_base64"]) == b"abc"
            assert result["availability"]["available"]
        assert not backend.replies


def test_invalid_unicode_in_body() -> None:
    with api() as (client, _, transports):
        body = json.dumps({**payload(), "\ud800": 1})
        response = client.post("/jobs", content=body, headers={"content-type": "application/json"})
        assert response.status_code == 422 and not transports
        assert response.json()["detail"]


@pytest.mark.parametrize(
    "spec",
    [
        json.dumps({"openapi": "3.0.3", "paths": {"/items/\ud800": {"get": {}}}}),
        json.dumps({"openapi": "3.0.3", "paths": {"/items/\udfff": {"get": {}}}}),
        '{"openapi": "3.0.3", "\\ud800": 1, "\\ud800": 2}',
        'openapi: 3.0.3\n"\\ud800": 1\n"\\ud800": 2\n',
    ],
    ids=["path-high", "path-low", "duplicate-key-json", "duplicate-key-yaml"],
)
def test_invalid_unicode_in_spec(spec: str) -> None:
    with api() as (client, _, transports):
        response = client.post("/jobs", json={**payload(), "spec": spec})
        assert response.status_code == 422 and not transports


def test_apps_do_not_share_jobs() -> None:
    with api() as (first, manager, _), api() as (second, _, _):
        job_id = first.post("/jobs", json=payload(max_cases=1)).json()["id"]
        manager.wait(job_id)
        assert second.get(f"/jobs/{job_id}").status_code == 404
