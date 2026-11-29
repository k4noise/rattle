import json
import socket
from collections import deque
from collections.abc import Iterable
from urllib.parse import parse_qsl

import httpcore
import httpx
import pytest

from rattle._http_transport import EOFTrackingTransport, SocketOption
from rattle.exceptions import InvalidCrashError, SenderStateError
from rattle.generation import RequestGenerator
from rattle.minimization import RequestMinimizer
from rattle.minimization_models import CrashSignature
from rattle.openapi import OpenAPIParser
from rattle.requests import MutationCase, RequestData, RequestParameter
from rattle.sending import HTTPSender

BASE = "http://api.example.test/api"
PROBE = "http://api.example.test/ready"
_READY = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
_FIXED_EOF = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\nConnection: close\r\n\r\nabc"
_CHUNKED = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
_BAD_CHUNK = _CHUNKED + b"XYZ\r\n"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Integration tests use MockTransport or a memory NetworkBackend")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


class TrackedTransport(httpx.MockTransport):
    closed = False

    def close(self) -> None:
        self.closed = True
        super().close()


def _case(*, body: bool = False) -> MutationCase:
    data = RequestData(
        "POST" if body else "GET",
        "/items",
        (RequestParameter("noise", "query", 0, "form", True),),
        {"boom": "BOOM"} if body else None,
        body,
    )
    return MutationCase(data, "wrong_type", "body" if body else "query", ("boom",))


def test_parser_generator_sender_and_minimizer_work_together_and_keep_client_ownership() -> None:
    spec = OpenAPIParser().parse("""
openapi: 3.0.3
paths:
  /items/{id}:
    post:
      parameters:
        - {name: id, in: path, required: true, schema: {type: integer, minimum: 1}}
        - {name: q, in: query, schema: {type: string}}
      requestBody:
        required: true
        content:
          application/json:
            schema:
              type: object
              required: [boom]
              properties:
                boom: {type: string, maxLength: 3}
                extra: {type: string}
""")
    case = next(
        case
        for case in RequestGenerator().generate(spec.endpoints[0])
        if case.kind == "too_long" and case.location == "body"
    )
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path != "/api/items/1":
            return httpx.Response(404)
        body = json.loads(request.content) if request.content else None
        boom = body.get("boom") if isinstance(body, dict) else None
        return httpx.Response(500 if isinstance(boom, str) and len(boom) > 3 else 422)

    transport = TrackedTransport(handler)
    with HTTPSender(BASE, transport=transport) as sender:
        initial = sender.send(case)
        assert initial.is_crash
        result = RequestMinimizer().minimize(initial, sender.send)
        assert not transport.closed
    assert transport.closed
    assert result.stop_reason == "completed" and result.reduced
    assert len(calls) == 1 + result.checks
    assert result.best is not None and result.best.request is not None
    assert result.best.request.url == BASE + "/items/1"
    assert result.best.request.content == b'{"boom":"aaaa"}'
    assert case.request.body == {"boom": "aaaa", "extra": "a"}
    assert result.best.case.kind == case.kind and result.best.case.path == case.path


def test_path_reduction_cannot_switch_between_item_and_collection_crashes() -> None:
    base = "http://api.example.test"
    path_parameter = RequestParameter("id", "path", "broken", "simple", False)
    case = MutationCase(
        RequestData(
            "GET",
            "/items/{id}",
            (path_parameter, RequestParameter("noise", "query", "unused", "form", True)),
        ),
        "wrong_type",
        "path",
        ("id",),
    )
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/items/broken":
            return httpx.Response(500, content=b"item failure")
        if request.url.path == "/items/":
            return httpx.Response(500, content=b"collection failure")
        return httpx.Response(404)

    with HTTPSender(base, transport=httpx.MockTransport(handler)) as sender:
        initial = sender.send(case)
        result = RequestMinimizer().minimize(initial, sender.send)
    assert result.stop_reason == "completed" and result.reduced
    assert result.best is not None and result.best.request is not None
    assert result.best.request.url == base + "/items/broken"
    assert result.best.response is not None and result.best.response.content == b"item failure"
    assert result.best.case.request.parameters == (path_parameter,)
    assert paths == ["/items/broken"] * (1 + result.checks)
    assert all(step.location != "path" for step in result.steps)
    assert case.request.parameters[0] == path_parameter


def test_query_values_are_reduced_without_changing_their_serialization_settings() -> None:
    case = MutationCase(
        RequestData(
            "GET",
            "/items",
            (RequestParameter("q", "query", "prefixBOOMsuffix", "form", True, True),),
        ),
        "wrong_type",
        "query",
        ("q",),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        pairs = parse_qsl(request.url.query.decode(), keep_blank_values=True)
        value = pairs[0][1] if len(pairs) == 1 and pairs[0][0] == "q" else ""
        return httpx.Response(500 if "BOOM" in value else 200)

    with HTTPSender(BASE, transport=httpx.MockTransport(handler)) as sender:
        result = RequestMinimizer().minimize(sender.send(case), sender.send)
    assert result.stop_reason == "completed" and result.best is not None
    assert result.best.request is not None
    assert parse_qsl(httpx.URL(result.best.request.url).query.decode()) == [("q", "BOOM")]
    parameter = result.best.case.request.parameters[0]
    assert parameter.allow_reserved and parameter.explode and parameter.style == "form"


def test_repeated_unavailability_stops_at_sender_threshold_and_retains_the_last_result() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) <= 2:  # исходное наблюдение и его перепроверка
            return httpx.Response(500)
        raise httpx.ConnectError("offline", request=request)

    with HTTPSender(BASE, max_unavailable=2, transport=httpx.MockTransport(handler)) as sender:
        initial = sender.send(_case(body=True))
        result = RequestMinimizer().minimize(initial, sender.send)
    assert result.stop_reason == "target_unavailable" and len(calls) == 4
    assert result.checks == 3 and result.best is not None
    assert result.best.request == initial.request and result.best.response == initial.response
    assert result.steps[-1].result.error is not None
    assert result.steps[-1].result.error.kind == "connection"
    assert result.steps[-1].result.request is not None
    assert result.steps[-1].result.request.content is None


def test_minimizer_does_not_reopen_a_closed_sender() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    with HTTPSender(BASE, transport=httpx.MockTransport(handler)) as sender:
        initial = sender.send(_case())
    with pytest.raises(SenderStateError):
        RequestMinimizer().minimize(initial, sender.send)
    assert len(calls) == 1


def test_unshippable_missing_path_is_not_a_minimization_input() -> None:
    def forbidden(request: httpx.Request) -> httpx.Response:
        raise AssertionError("No HTTP request should be sent")

    case = MutationCase(RequestData("GET", "/items/{id}"), "missing_required", "path", ("id",))
    with HTTPSender(BASE, transport=httpx.MockTransport(forbidden)) as sender:
        initial = sender.send(case)
        assert initial.outcome == "unsendable"
        with pytest.raises(InvalidCrashError):
            RequestMinimizer().minimize(initial, sender.send)


class RecordingStream(httpcore.MockStream):
    def __init__(self, reply: bytes) -> None:
        super().__init__([reply])
        self.writes: list[bytes] = []
        self.closed = False

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.writes.append(buffer)
        super().write(buffer, timeout=timeout)

    def close(self) -> None:
        self.closed = True
        super().close()


class MemoryBackend(httpcore.NetworkBackend):
    def __init__(self, replies: list[bytes]) -> None:
        self.replies = deque(replies)
        self.streams: list[RecordingStream] = []

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.NetworkStream:
        assert self.replies, "Unexpected connection or replay"
        stream = RecordingStream(self.replies.popleft())
        self.streams.append(stream)
        return stream


@pytest.mark.parametrize(
    "wire",
    [
        _FIXED_EOF,
        _CHUNKED + b"A\r\nabc",
        _CHUNKED + b"3\r\nabc\r\n",
        _CHUNKED + b"3\r\nabc\r\n0\r\nX-Trailer: partial",
    ],
)
def test_real_http_parser_interruption_remains_a_reproducible_crash_during_reduction(
    wire: bytes,
) -> None:
    backend = MemoryBackend([wire, _READY] * 3)
    transport = EOFTrackingTransport(network_backend=backend)
    with HTTPSender(BASE, availability_url=PROBE, transport=transport) as sender:
        initial = sender.send(_case())
        result = RequestMinimizer(max_checks=2).minimize(initial, sender.send)
    assert result.stop_reason == "completed" and result.reduced and result.checks == 2
    assert result.signature == CrashSignature("peer_eof", 200)
    assert result.best is not None and result.best.case.request.parameters == ()
    assert result.best.response is not None and result.best.response.peer_eof
    assert result.best.response.content == b"abc" and not result.best.response.complete
    assert result.best.error is not None and result.best.error.kind == "protocol"
    assert result.best.availability is not None and result.best.availability.available
    assert not backend.replies and all(stream.closed for stream in backend.streams)
    assert [stream.writes[0].split(b"\r\n", 1)[0] for stream in backend.streams] == [
        b"GET /api/items?noise=0 HTTP/1.1",
        b"GET /ready HTTP/1.1",
        b"GET /api/items?noise=0 HTTP/1.1",
        b"GET /ready HTTP/1.1",
        b"GET /api/items HTTP/1.1",
        b"GET /ready HTTP/1.1",
    ]


@pytest.mark.parametrize("wire", [b"NOT HTTP\r\n\r\n", _BAD_CHUNK])
def test_live_probe_does_not_make_a_different_protocol_failure_reproduce_an_eof(
    wire: bytes,
) -> None:
    backend = MemoryBackend([_FIXED_EOF, _READY, wire, _READY])
    with HTTPSender(
        BASE, availability_url=PROBE, transport=EOFTrackingTransport(network_backend=backend)
    ) as sender:
        result = RequestMinimizer().minimize(sender.send(_case()), sender.send)
    assert result.stop_reason == "not_reproduced" and result.best is None
    assert result.checks == 1 and result.steps[0].result.outcome == "network_error"
    assert not backend.replies


def test_real_malformed_chunk_candidate_is_rejected_without_replacing_the_best_eof() -> None:
    backend = MemoryBackend([_FIXED_EOF, _READY, _FIXED_EOF, _READY, _BAD_CHUNK, _READY])
    with HTTPSender(
        BASE, availability_url=PROBE, transport=EOFTrackingTransport(network_backend=backend)
    ) as sender:
        result = RequestMinimizer().minimize(sender.send(_case()), sender.send)
    assert result.stop_reason == "completed" and not result.reduced
    assert (
        result.best is not None
        and result.best.response is not None
        and result.best.response.peer_eof
    )
    last = result.steps[-1]
    assert not last.accepted and last.result.outcome == "network_error"
    assert last.result.response is not None and not last.result.response.peer_eof
    assert last.result.availability is not None and last.result.availability.available
    assert not backend.replies
