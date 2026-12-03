"""Оба приложения работают через реальные TCP/HTTP на loopback, без MockTransport."""

import multiprocessing
import socket
import subprocess
import sys
from base64 import b64decode
from collections.abc import Iterator
from contextlib import contextmanager
from multiprocessing.connection import Connection
from threading import Event
from time import monotonic
from unittest.mock import patch

import httpx
import pytest
import uvicorn

from rattle.demo_job import build_demo_job
from rattle.job_models import CrashList, JobCreate, JobView, RequestView

_CONNECT = socket.socket.connect


def _loopback_connect(sock: socket.socket, address: tuple[str, int]) -> None:
    if not isinstance(address, tuple) or address[0] != "127.0.0.1":
        raise AssertionError(f"E2E may only connect to IPv4 loopback, got {address!r}")
    _CONNECT(sock, address)


@pytest.fixture(autouse=True)
def _no_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket.socket, "connect", _loopback_connect)


def _serve(application: str, listener: socket.socket, ready: Connection) -> None:
    """Отдельный процесс позволяет ограничить даже аварийное завершение теста."""

    class Server(uvicorn.Server):
        async def startup(self, sockets: list[socket.socket] | None = None) -> None:
            await super().startup(sockets=sockets)
            ready.send(("ready" if self.started else "error", "ASGI startup did not complete"))

    try:
        config = uvicorn.Config(
            application,
            host="127.0.0.1",
            port=0,
            loop="asyncio",
            http="h11",
            ws="none",
            lifespan="on",
            log_config=None,
            access_log=False,
            log_level="warning",
            timeout_keep_alive=1,
            timeout_graceful_shutdown=2,
        )
        with patch.object(socket.socket, "connect", _loopback_connect):
            Server(config).run(sockets=[listener])
    except BaseException as error:
        try:
            ready.send(("error", f"{type(error).__name__}: {error}"))
        except (EOFError, OSError):
            pass
        raise
    finally:
        ready.close()
        listener.close()


@contextmanager
def live_server(application: str) -> Iterator[str]:
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))  # Порт резервируется до старта, без find-free-port race.
        port = listener.getsockname()[1]
        process = context.Process(target=_serve, args=(application, listener, child))
        process.start()
        child.close()
        started = False
        try:
            if not parent.poll(10):
                raise TimeoutError(f"Startup deadline exceeded for {application}")
            try:
                status, detail = parent.recv()
            except EOFError as error:
                raise RuntimeError(f"Server exited before startup: {application}") from error
            if status != "ready" or not process.is_alive():
                raise RuntimeError(f"Startup failed for {application}: {detail}")
            started = True
            yield f"http://127.0.0.1:{port}"
        finally:
            parent.close()
            if process.is_alive():
                process.terminate()  # SIGTERM обрабатывается Uvicorn: shutdown lifespan и клиентов.
            process.join(5)
            forced = process.is_alive()
            if forced:
                process.kill()  # Только аварийный fallback, не обычное завершение.
                process.join(3)
            alive = process.is_alive()
            exitcode = process.exitcode
            if not alive:
                process.close()
            assert not alive, f"Leaked server process for {application}"
            assert not forced, f"Graceful shutdown deadline exceeded for {application}"
            if started:
                assert exitcode in (0, -15), (
                    f"Server exited unexpectedly: {application}: {exitcode}"
                )


def wait_for_job(client: httpx.Client, location: str) -> JobView:
    deadline = monotonic() + 10
    pause = Event()
    while (remaining := deadline - monotonic()) > 0:
        response = client.get(location, timeout=min(2, remaining))
        response.raise_for_status()
        job = JobView.model_validate_json(response.content)
        if job.status in {"completed", "failed", "cancelled"}:
            return job
        pause.wait(min(0.01, remaining))
    raise TimeoutError("Job did not finish within the E2E deadline")


def replay(client: httpx.Client, view: RequestView) -> httpx.Response:
    headers = [(name.encode("ascii"), value.encode("latin-1")) for name, value in view.headers]
    content = None if view.content_base64 is None else b64decode(view.content_base64, validate=True)
    request = httpx.Request(view.method, view.url, headers=headers, content=content)
    assert request.headers.raw == headers
    assert request.url.raw_path == httpx.URL(view.url).raw_path
    return client.send(request)


def test_demo_pipeline_over_real_http_groups_reduces_and_replays_the_same_bug() -> None:
    with (
        live_server("rattle.demo:app") as target,
        live_server("rattle.api:app") as control,
        httpx.Client(
            base_url=control, timeout=2, trust_env=False, follow_redirects=False
        ) as client,
    ):
        assert client.get(target + "/health").json() == {"status": "ok"}
        assert client.get("/docs").status_code == 200
        created = subprocess.run(
            [sys.executable, "-W", "error", "-m", "rattle.demo_job", "--base-url", target],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        assert not created.stderr
        data = JobCreate.model_validate_json(created.stdout)
        schema = client.get(target + "/openapi.json")
        assert schema.status_code == 200
        # Точный ответ FastAPI, не статическая или исправленная копия.
        assert data.spec == schema.text
        assert data.base_url == target and data.availability_url == target + "/health"
        submitted = client.post("/jobs", json=data.model_dump(mode="json"))
        assert submitted.status_code == 202, submitted.text
        location = submitted.headers["location"]
        assert location == "/jobs/" + submitted.json()["id"]
        job = wait_for_job(client, location)
        assert job.status == job.stop_reason == "completed", job
        assert job.error is None and not job.warnings
        assert job.progress.crashes == 2 and job.progress.crash_groups == 1
        assert job.progress.unsendable == 1 and job.progress.responses > 0
        assert job.progress.network_errors == job.progress.serialization_errors == 0
        assert job.progress.endpoints_total == job.progress.endpoints_completed == 1
        response = client.get(location + "/crashes")
        assert response.status_code == 200
        groups = CrashList.model_validate_json(response.content)
        assert groups.total == len(groups.crashes) == 1
        group = groups.crashes[0]
        assert group.id == 1 and group.occurrences == job.progress.crashes
        assert (
            group.minimization.state == "finished" and group.minimization.stop_reason == "completed"
        )
        assert job.progress.minimization_checks == group.minimization.checks > 1
        assert job.progress.checks == job.progress.cases_checked + group.minimization.checks
        original, best = group.original, group.minimization.best
        assert best is not None and original.request is not None and best.request is not None
        assert best.mutation == original.mutation
        assert original.mutation.kind == "below_minimum" and original.mutation.path == ("quantity",)
        assert best.request.method == original.request.method == "POST"
        before, after = httpx.URL(original.request.url), httpx.URL(best.request.url)
        assert (before.scheme, before.host, before.port) == (after.scheme, after.host, after.port)
        assert before.raw_path.split(b"?", 1)[0] == after.raw_path == b"/items/demo/quote"
        assert before.query and not after.query
        assert (
            original.request.content_base64 is not None and best.request.content_base64 is not None
        )
        original_body = b64decode(original.request.content_base64)
        best_body = b64decode(best.request.content_base64)
        assert len(best_body) < len(original_body)
        assert best_body == b'{"quantity":0}'
        assert any(name.lower() == "x-demo" for name, _ in original.request.headers)
        assert not any(name.lower() == "x-demo" for name, _ in best.request.headers)
        for result in (original, best):
            assert result.response is not None and result.response.status_code == 500
            assert result.request is not None
            repeated = replay(client, result.request)
            assert repeated.request.method == result.request.method == "POST"
            assert repeated.request.url.raw_path == httpx.URL(result.request.url).raw_path
            assert repeated.request.url.raw_path.split(b"?", 1)[0] == b"/items/demo/quote"
            assert repeated.status_code == result.response.status_code
            assert repeated.json()["bug"] == "zero_quantity"
        assert client.get(target + "/health").status_code == 200
        assert CrashList.model_validate_json(client.get(location + "/crashes").content) == groups
        assert client.delete(location).status_code == 204
        assert client.get(location).status_code == 404


def test_an_ordinary_422_is_not_recorded_as_a_crash_over_real_http() -> None:
    with (
        live_server("rattle.demo:app") as target,
        live_server("rattle.api:app") as control,
        httpx.Client(
            base_url=control, timeout=2, trust_env=False, follow_redirects=False
        ) as client,
    ):
        body = build_demo_job(target, client).model_dump(mode="json")
        # Та же живая схема, но только первые варианты: отсутствующий path-параметр
        # не отправляется, неверный тип item_id получает обычный 422 от FastAPI.
        body["options"]["max_cases"] = 2
        submitted = client.post("/jobs", json=body)
        assert submitted.status_code == 202
        location = submitted.headers["location"]
        job = wait_for_job(client, location)
        assert job.status == "completed" and job.stop_reason == "case_limit"
        assert job.progress.cases_checked == 2
        assert job.progress.responses == job.progress.unsendable == 1
        assert job.error is None and not job.warnings
        assert job.progress.network_errors == job.progress.serialization_errors == 0
        assert (
            job.progress.crashes
            == job.progress.crash_groups
            == job.progress.minimization_checks
            == 0
        )
        assert job.last_result is not None and job.last_result.response is not None
        assert job.last_result.response.status_code == 422
        assert client.get(location + "/crashes").json() == {
            "job_id": job.id,
            "total": 0,
            "crashes": [],
        }
        assert client.delete(location).status_code == 204


def test_servers_and_reserved_ports_are_released_when_the_test_body_fails() -> None:
    pids = {child.pid for child in multiprocessing.active_children()}
    urls: list[str] = []
    with pytest.raises(RuntimeError, match="intentional test failure"):
        with live_server("rattle.demo:app") as target, live_server("rattle.api:app") as control:
            urls.extend((target, control))
            raise RuntimeError("intentional test failure")
    assert {child.pid for child in multiprocessing.active_children()} == pids
    for url in urls:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            port = httpx.URL(url).port
            assert port is not None
            listener.bind(("127.0.0.1", port))


def test_failed_server_startup_is_reported_and_the_process_is_joined() -> None:
    pids = {child.pid for child in multiprocessing.active_children()}
    with pytest.raises(RuntimeError, match="Startup failed"):
        with live_server("rattle._does_not_exist:app"):
            raise AssertionError("Broken application must not become ready")
    assert {child.pid for child in multiprocessing.active_children()} == pids
