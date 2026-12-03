import json
import socket

import pytest
from fastapi.testclient import TestClient

from rattle.api import create_app
from rattle.demo import app
from rattle.generation import RequestGenerator
from rattle.openapi import OpenAPIParser
from rattle.serialization import RequestSerializer


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Demo unit tests must not connect to sockets")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


@pytest.fixture
def demo_spec() -> str:
    with TestClient(app) as client:
        response = client.get("/openapi.json")
        assert response.status_code == 200
        assert response.json() == app.openapi()
        return response.text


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
        for body in (
            {"quantity": 0},
            {"quantity": 0, "note": "noise", "tags": ["extra"]},
            {"quantity": 1, "pack_size": 0},
        ):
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
        {"quantity": True},
        {"quantity": 0.0},
        {"quantity": 1.0},
        {"quantity": -1},
        {"quantity": 3},
        {"quantity": 1, "note": 0},
        {"quantity": 1, "note": "short"},
        {"quantity": 1, "tags": [0]},
        {"quantity": 1, "pack_size": False},
        {"quantity": 1, "pack_size": 0.0},
        {"quantity": 1, "pack_size": -1},
        {"quantity": 1, "pack_size": 3},
    ],
)
def test_other_invalid_data_is_422_from_fastapi_not_a_demo_bug(body: object) -> None:
    with TestClient(app) as client:
        response = client.post("/items/demo/quote", json=body)
        assert response.status_code == 422
        assert isinstance(response.json()["detail"], list)


def test_unknown_fields_use_pydantic_default_without_unsupported_additional_properties() -> None:
    with TestClient(app) as client:
        response = client.post("/items/demo/quote", json={"quantity": 1, "unknown": True})
        assert response.status_code == 200


@pytest.mark.parametrize(
    ("content", "status"), [(b"", 422), (b"not-json", 422), (b"\xff", 400), (b'{"quantity":', 422)]
)
def test_invalid_or_missing_json_is_rejected(content: bytes, status: int) -> None:
    with TestClient(app) as client:
        response = client.post(
            "/items/demo/quote", content=content, headers={"content-type": "application/json"}
        )
        assert response.status_code == status


@pytest.mark.parametrize(
    ("path", "status"),
    [("/items/other/quote", 422), ("/items//quote", 404), ("/items/demo", 404)],
)
def test_invalid_route_is_not_misreported_as_the_demo_bug(path: str, status: int) -> None:
    with TestClient(app) as client:
        assert client.post(path, json={"quantity": 1}).status_code == status
        assert client.get("/items/demo/quote").status_code == 405


def test_demo_is_opt_in_and_not_mounted_into_the_control_api() -> None:
    with TestClient(create_app()) as control:
        assert control.get("/health").status_code == 404
        assert control.post("/items/demo/quote", json={"quantity": 0}).status_code == 404
    with TestClient(app) as demo:
        assert demo.get("/docs").status_code == 404
        assert demo.get("/openapi.json").status_code == 200


def test_generated_openapi_is_supported_without_const_or_schema_rewriting(demo_spec: str) -> None:
    spec = OpenAPIParser().parse(demo_spec)
    assert not spec.warnings
    assert [(endpoint.method, endpoint.path) for endpoint in spec.endpoints] == [
        ("POST", "/items/{item_id}/quote")
    ]
    endpoint = spec.endpoints[0]
    item_id = next(parameter for parameter in endpoint.parameters if parameter.name == "item_id")
    assert item_id.schema.enum == ("demo",)  # Literal["demo"] вместо Enum сломал бы разбор.
    assert endpoint.request_body is not None and endpoint.request_body.required
    body = endpoint.request_body.schema
    assert body.schema_type == "object" and body.required_fields == frozenset({"quantity"})
    for name in ("quantity", "pack_size"):
        count = body.properties[name]
        assert count.schema_type == "integer" and count.minimum == 1 and count.maximum == 2
    assert body.properties["note"].min_length == 16
    assert body.properties["note"].max_length == 32


def test_generated_spec_produces_a_valid_base_and_two_detectable_zero_mutations(
    demo_spec: str,
) -> None:
    spec = OpenAPIParser().parse(demo_spec)
    endpoint = spec.endpoints[0]
    base = RequestGenerator().build_base(endpoint)
    assert not base.warnings
    serializer = RequestSerializer("http://testserver")
    serialized = serializer.serialize(base)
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
        for case in RequestGenerator().generate(endpoint):
            if case.kind == "missing_required" and case.location == "path":
                continue  # unsendable, не подменяем отсутствие path-параметра другой целью.
            request = serializer.serialize(case.request)
            response = client.request(
                request.method, request.url, headers=list(request.headers), content=request.content
            )
            if response.status_code == 500:
                crashes.append(case)
                assert response.json()["bug"] == "zero_quantity"
                assert request.content is not None
                assert json.loads(request.content)[case.path[0]] == 0
            else:
                ordinary.append(response.status_code)
        assert len(crashes) == 2
        assert all(case.kind == "below_minimum" and case.location == "body" for case in crashes)
        assert [case.path for case in crashes] == [("quantity",), ("pack_size",)]
        assert 200 in ordinary and 422 in ordinary
