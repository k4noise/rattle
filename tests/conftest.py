import socket

import pytest

from rattle.openapi import OpenAPIParser


@pytest.fixture
def parser() -> OpenAPIParser:
    return OpenAPIParser()


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Тест не должен открывать сетевые соединения")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
