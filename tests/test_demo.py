import json
import socket
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rattle.api import create_app
from rattle.demo import app
from rattle.generation import RequestGenerator
from rattle.job_models import JobCreate
from rattle.openapi import OpenAPIParser
from rattle.serialization import RequestSerializer

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Demo unit tests must not connect to sockets")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


@pytest.mark.parametrize("quantity", [1, 2])
def test_valid_quotes_work_and_health_is_safe_and_repeatable(quantity: int) -> None:
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        response = client.post("/items/demo/quote", json={"quantity": quantity})
        assert response.status_code == 200
        assert response.json() == {"item_id": "demo", "total": 100 * quantity}
        assert client.get("/health").json() == {"status": "ok"}


def test_only_exact_integer_zero_triggers_the_stable_bug_without_stopping_the_server() -> None:
    with TestClient(app) as client:
        for body in ({"quantity": 0}, {"quantity": 0, "note": "noise", "tags": ["extra"]}):
            for _ in range(2):
                response = client.post("/items/demo/quote?trace=anything", json=body)
                assert response.status_code == 500
                assert response.json()["bug"] == "zero_quantity"
        assert client.get("/health").status_code == 200
        assert client.post("/items/demo/quote", json={"quantity": 1}).status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {},
        {"quantity": ""},
        {"quantity": False},
        {"quantity": 0.0},
        {"quantity": -1},
        {"quantity": 3},
        {"quantity": 1, "note": 0},
        {"quantity": 1, "tags": [0]},
        {"quantity": 1, "unknown": True},
    ],
)
def test_other_invalid_data_is_422_not_a_demo_bug(body: object) -> None:
    with TestClient(app) as client:
        assert client.post("/items/demo/quote", json=body).status_code == 422


@pytest.mark.parametrize("content", [b"", b"not-json", b"\xff", b'{"quantity":'])
def test_invalid_or_missing_json_is_rejected(content: bytes) -> None:
    with TestClient(app) as client:
        response = client.post(
            "/items/demo/quote", content=content, headers={"content-type": "application/json"}
        )
        assert response.status_code == 422


@pytest.mark.parametrize("path", ["/items/other/quote", "/items//quote", "/items/demo"])
def test_invalid_route_is_not_misreported_as_the_demo_bug(path: str) -> None:
    with TestClient(app) as client:
        assert client.post(path, json={"quantity": 0}).status_code == 404
        assert client.get("/items/demo/quote").status_code == 405


def test_demo_is_opt_in_and_not_mounted_into_the_control_api() -> None:
    with TestClient(create_app()) as control:
        assert control.get("/health").status_code == 404
        assert control.post("/items/demo/quote", json={"quantity": 0}).status_code == 404
    with TestClient(app) as demo:
        assert demo.get("/docs").status_code == 404
        assert demo.get("/openapi.json").status_code == 404


def test_demo_payload_preserves_exact_supported_spec_and_all_base_values_are_accepted() -> None:
    payload = JobCreate.model_validate_json(
        (EXAMPLES / "demo-job.json").read_text(encoding="utf-8")
    )
    assert payload.spec == (EXAMPLES / "demo-openapi.yaml").read_text(encoding="utf-8")
    assert payload.base_url == "http://127.0.0.1:8001"
    assert payload.availability_url == payload.base_url + "/health"
    spec = OpenAPIParser().parse(payload.spec)
    assert len(spec.endpoints) == 1 and not spec.warnings
    base = RequestGenerator().build_base(spec.endpoints[0])
    assert not base.warnings
    serialized = RequestSerializer(payload.base_url).serialize(base)
    with TestClient(app) as client:
        response = client.request(
            serialized.method,
            serialized.url,
            headers=list(serialized.headers),
            content=serialized.content,
        )
        assert response.status_code == 200
        crashes = []
        ordinary = []
        for case in RequestGenerator().generate(spec.endpoints[0]):
            if case.kind == "missing_required" and case.location == "path":
                continue  # unsendable, не подменяем отсутствие path-параметра другой целью.
            request = RequestSerializer(payload.base_url).serialize(case.request)
            response = client.request(
                request.method, request.url, headers=list(request.headers), content=request.content
            )
            if response.status_code == 500:
                crashes.append(case)
                assert response.json()["bug"] == "zero_quantity"
            else:
                ordinary.append(response.status_code)
        assert len(crashes) == 2
        assert [case.kind for case in crashes] == ["outside_enum", "below_minimum"]
        assert all(case.location == "body" and case.path == ("quantity",) for case in crashes)
        assert 200 in ordinary and 422 in ordinary
        assert all(
            json.loads(
                RequestSerializer(payload.base_url).serialize(case.request).content or b"null"
            )["quantity"]
            == 0
            for case in crashes
        )
