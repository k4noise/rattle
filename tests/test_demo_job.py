import json
import socket
from unittest.mock import patch

import httpx
import pytest

from rattle import demo_job
from rattle.demo import app
from rattle.exceptions import InvalidOpenAPISpecError
from rattle.job_models import JobCreate


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Demo job unit tests must not connect to sockets")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


@pytest.fixture
def generated_spec() -> str:
    return json.dumps(app.openapi(), ensure_ascii=False, indent=3) + "\n"


def test_job_fetches_exact_generated_spec_and_updates_both_target_urls(generated_spec: str) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200, text=generated_spec, headers={"content-type": "application/json"}
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        job = demo_job.build_demo_job("http://127.0.0.1:12345/", client)
        assert not client.is_closed  # build_demo_job не закрывает чужой клиент.
    assert [(request.method, str(request.url)) for request in requests] == [
        ("GET", "http://127.0.0.1:12345/openapi.json")
    ]
    assert job.spec == generated_spec
    assert job.base_url == "http://127.0.0.1:12345"
    assert job.availability_url == "http://127.0.0.1:12345/health"
    assert job.options.minimize and job.options.max_crashes > 1
    assert job.options.max_minimization_checks == 50


@pytest.mark.parametrize("status", [302, 404, 500])
def test_failed_fetch_is_not_replaced_with_a_static_schema(status: int) -> None:
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, text="not a schema"))
    ) as client:
        with pytest.raises(httpx.HTTPStatusError):
            demo_job.build_demo_job("http://127.0.0.1:8001", client)


def test_fetch_timeout_is_not_hidden() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("demo schema timeout", request=request)

    with httpx.Client(transport=httpx.MockTransport(timeout)) as client:
        with pytest.raises(httpx.ReadTimeout, match="demo schema timeout"):
            demo_job.build_demo_job("http://127.0.0.1:8001", client)


def test_unsupported_const_is_reported_instead_of_silently_rewriting_the_schema(
    generated_spec: str,
) -> None:
    document = json.loads(generated_spec)
    parameters = document["paths"]["/items/{item_id}/quote"]["post"]["parameters"]
    parameters[0]["schema"] = {"type": "string", "const": "demo"}
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=document))
    ) as client:
        with pytest.raises(InvalidOpenAPISpecError, match="const"):
            demo_job.build_demo_job("http://127.0.0.1:8001", client)


@pytest.mark.parametrize(
    ("argv", "base_url"),
    [
        ([], "http://127.0.0.1:8001"),
        (["--base-url", "http://127.0.0.1:54321"], "http://127.0.0.1:54321"),
    ],
)
def test_cli_outputs_only_a_ready_job_and_closes_its_client(
    argv: list[str], base_url: str, generated_spec: str, capsys: pytest.CaptureFixture[str]
) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=generated_spec))
    )
    with patch("rattle.demo_job.httpx.Client", return_value=client) as factory:
        demo_job.main(argv)
        factory.assert_called_once_with(timeout=2, trust_env=False, follow_redirects=False)
    assert client.is_closed
    output = capsys.readouterr()
    assert not output.err
    job = JobCreate.model_validate_json(output.out)
    assert job.spec == generated_spec and job.base_url == base_url
    assert job.availability_url == base_url + "/health"


def test_cli_closes_its_client_without_emitting_a_job_on_invalid_spec(
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"openapi": "2.0"}))
    )
    with patch("rattle.demo_job.httpx.Client", return_value=client):
        with pytest.raises(InvalidOpenAPISpecError):
            demo_job.main([])
    assert client.is_closed
    assert not capsys.readouterr().out
