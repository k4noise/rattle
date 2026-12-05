import json

import pytest

from rattle.exceptions import InvalidOpenAPISpecError
from rattle.openapi import OpenAPIParser


def test_json_spec(parser: OpenAPIParser) -> None:
    raw = json.dumps(
        {
            "openapi": "3.0.3",
            "info": {"title": "Users API"},
            "paths": {
                "/users/{user_id}": {
                    "get": {
                        "operationId": "get_user",
                        "parameters": [
                            {
                                "name": "user_id",
                                "in": "path",
                                "schema": {"type": "integer", "minimum": 1},
                            },
                            {
                                "name": "verbose",
                                "in": "query",
                                "required": False,
                                "schema": {"type": "boolean"},
                            },
                            {
                                "name": "X-Trace-Id",
                                "in": "header",
                                "schema": {"type": "string", "minLength": 4},
                            },
                        ],
                    }
                },
                "/users": {
                    "post": {
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["name", "role"],
                                        "properties": {
                                            "name": {
                                                "type": "string",
                                                "minLength": 2,
                                                "maxLength": 50,
                                            },
                                            "role": {
                                                "type": "string",
                                                "enum": ["admin", "user"],
                                            },
                                            "age": {
                                                "type": "integer",
                                                "minimum": 0,
                                                "maximum": 120,
                                            },
                                        },
                                    }
                                }
                            },
                        }
                    }
                },
            },
        }
    )

    spec = parser.parse(raw)

    assert len(spec.endpoints) == 2

    get_user = spec.endpoints[0]
    assert get_user.method == "GET"
    assert get_user.path == "/users/{user_id}"
    assert len(get_user.parameters) == 3
    assert get_user.parameters[0].name == "user_id"
    assert get_user.parameters[0].location == "path"
    assert get_user.parameters[0].required is True
    assert get_user.parameters[0].schema.schema_type == "integer"
    assert get_user.parameters[0].schema.minimum == 1

    create_user = spec.endpoints[1]
    assert create_user.method == "POST"
    assert create_user.request_body is not None
    assert create_user.request_body.required is True
    assert create_user.request_body.content_type == "application/json"

    body_schema = create_user.request_body.schema
    assert body_schema.schema_type == "object"
    assert body_schema.required_fields == frozenset({"name", "role"})
    assert body_schema.properties["name"].min_length == 2
    assert body_schema.properties["name"].max_length == 50
    assert body_schema.properties["role"].enum == ("admin", "user")
    assert body_schema.properties["age"].maximum == 120


def test_yaml_spec(parser: OpenAPIParser) -> None:
    raw = """
openapi: "3.0.1"
info:
  title: Orders API
paths:
  /orders/{order_id}:
    summary: Order endpoint
    parameters:
      - $ref: "#/components/parameters/OrderId"
      - name: expand
        in: query
        required: false
        schema:
          type: boolean
    get:
      parameters:
        - name: expand
          in: query
          required: true
          schema:
            type: string
            enum: ["items", "customer"]
    post:
      requestBody:
        $ref: "#/components/requestBodies/OrderBody"
components:
  parameters:
    OrderId:
      name: order_id
      in: path
      schema:
        type: string
  requestBodies:
    OrderBody:
      required: true
      content:
        application/json:
          schema:
            $ref: "#/components/schemas/OrderInput"
  schemas:
    Address:
      type: object
      required: ["city"]
      properties:
        city:
          type: string
    OrderInput:
      type: object
      properties:
        billing:
          $ref: "#/components/schemas/Address"
        shipping:
          $ref: "#/components/schemas/Address"
        tags:
          type: array
          items:
            type: string
"""

    spec = parser.parse(raw.encode("utf-8"))
    assert len(spec.endpoints) == 2

    get_order = spec.endpoints[0]
    assert get_order.method == "GET"
    assert len(get_order.parameters) == 2
    expand_param = next(p for p in get_order.parameters if p.name == "expand")
    assert expand_param.required is True
    assert expand_param.schema.schema_type == "string"
    assert expand_param.schema.enum == ("items", "customer")

    post_order = spec.endpoints[1]
    assert post_order.request_body is not None
    assert post_order.request_body.required is True
    order_schema = post_order.request_body.schema
    assert order_schema.properties["billing"].properties["city"].schema_type == "string"
    assert order_schema.properties["shipping"].properties["city"].schema_type == "string"
    assert order_schema.properties["tags"].schema_type == "array"
    assert order_schema.properties["tags"].items is not None
    assert order_schema.properties["tags"].items.schema_type == "string"


def test_recursive_ref(parser: OpenAPIParser) -> None:
    raw = """
openapi: "3.0.3"
paths:
  /nodes:
    post:
      requestBody:
        content:
          application/json:
            schema:
              $ref: "#/components/schemas/Node"
components:
  schemas:
    Node:
      type: object
      required: ["value"]
      properties:
        value:
          type: integer
        next:
          $ref: "#/components/schemas/Node"
        children:
          type: array
          items:
            $ref: "#/components/schemas/Node"
"""

    spec = parser.parse(raw)
    body = spec.endpoints[0].request_body
    assert body is not None

    node = body.schema
    assert node.properties["value"].schema_type == "integer"
    assert node.properties["next"].is_recursive is True
    assert node.properties["children"].items is not None
    assert node.properties["children"].items.is_recursive is True


def test_ref_cycle(parser: OpenAPIParser) -> None:
    raw = """
openapi: "3.0.3"
paths:
  /loop:
    post:
      requestBody:
        content:
          application/json:
            schema:
              $ref: "#/components/schemas/A"
components:
  schemas:
    A:
      $ref: "#/components/schemas/B"
    B:
      $ref: "#/components/schemas/A"
"""

    with pytest.raises(InvalidOpenAPISpecError, match="Циклическая ссылка"):
        parser.parse(raw)


@pytest.mark.parametrize(
    "raw_spec",
    [
        "",
        "   ",
        b"\xff\xfe",
        "{broken json",
        "- item1\n- item2",
        json.dumps({"swagger": "2.0", "paths": {"/ping": {"get": {}}}}),
        json.dumps({"openapi": "3.0.3"}),
        json.dumps({"openapi": "3.0.3", "paths": {}}),
        json.dumps(
            {
                "openapi": "3.0.3",
                "paths": {"bad_path": {"get": {}}},
            }
        ),
        json.dumps(
            {
                "openapi": "3.0.3",
                "paths": {"/x": {"get": {"parameters": [{"name": "a", "in": "body"}]}}},
            }
        ),
        json.dumps({"openapi": "3.0.3", "paths": {"/x/{id}": {"get": {}}}}),
        json.dumps(
            {
                "openapi": "3.0.3",
                "paths": {
                    "/x": {
                        "get": {
                            "parameters": [
                                {"name": "X-Mode", "in": "header"},
                                {"name": "x-mode", "in": "header"},
                            ]
                        }
                    }
                },
            }
        ),
        json.dumps(
            {
                "openapi": "3.0.3",
                "paths": {
                    "/x/{id}": {
                        "get": {"parameters": [{"name": "id", "in": "path", "required": False}]}
                    }
                },
            }
        ),
        json.dumps(
            {
                "openapi": "3.0.3",
                "paths": {
                    "/x": {
                        "post": {
                            "requestBody": {
                                "content": {
                                    "application/json": {
                                        "schema": {"$ref": "#/components/schemas/Missing"}
                                    }
                                }
                            }
                        }
                    }
                },
            }
        ),
        json.dumps(
            {
                "openapi": "3.0.3",
                "paths": {
                    "/x": {
                        "post": {
                            "requestBody": {
                                "content": {
                                    "application/json": {"schema": {"$ref": "other.yaml#/User"}}
                                }
                            }
                        }
                    }
                },
            }
        ),
    ],
)
def test_invalid_specs(parser: OpenAPIParser, raw_spec: str | bytes) -> None:
    with pytest.raises(InvalidOpenAPISpecError):
        parser.parse(raw_spec)


def test_nullable_forms(parser: OpenAPIParser) -> None:
    raw = json.dumps(
        {
            "openapi": "3.1.0",
            "paths": {
                "/items": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "label": {"type": ["string", "null"], "minLength": 1},
                                            "count": {
                                                "anyOf": [
                                                    {"type": "integer", "minimum": 0},
                                                    {"type": "null"},
                                                ]
                                            },
                                            "extra": {
                                                "nullable": True,
                                                "allOf": [{"$ref": "#/components/schemas/Tag"}],
                                            },
                                        },
                                    }
                                }
                            }
                        }
                    }
                },
                "/upload": {
                    "post": {
                        "requestBody": {
                            "content": {"multipart/form-data": {"schema": {"type": "object"}}}
                        }
                    }
                },
            },
            "components": {
                "schemas": {
                    "Tag": {"type": "string", "maxLength": 16},
                }
            },
        }
    )

    spec = parser.parse(raw)
    assert len(spec.endpoints) == 2

    items_body = spec.endpoints[0].request_body
    assert items_body is not None
    assert items_body.schema.properties["label"].schema_type == "string"
    assert items_body.schema.properties["label"].nullable is True
    assert items_body.schema.properties["label"].min_length == 1
    assert items_body.schema.properties["count"].schema_type == "integer"
    assert items_body.schema.properties["count"].nullable is True
    assert items_body.schema.properties["count"].minimum == 0
    assert items_body.schema.properties["extra"].schema_type == "string"
    assert items_body.schema.properties["extra"].nullable is True
    assert items_body.schema.properties["extra"].max_length == 16

    upload_endpoint = spec.endpoints[1]
    assert upload_endpoint.request_body is None


def test_pointer_escapes(parser: OpenAPIParser) -> None:
    raw = json.dumps(
        {
            "openapi": "3.0.3",
            "paths": {
                "/custom": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/problem+json": {
                                    "schema": {"$ref": "#/components/schemas/User~1Profile~0V1"}
                                }
                            }
                        }
                    }
                }
            },
            "components": {
                "schemas": {
                    "User/Profile~V1": {
                        "type": "object",
                        "properties": {"id": {"type": "integer"}},
                    }
                }
            },
        }
    )

    spec = parser.parse(raw)
    body = spec.endpoints[0].request_body
    assert body is not None
    assert body.content_type == "application/problem+json"
    assert body.schema.properties["id"].schema_type == "integer"


def _body_spec(path: str, schema: object, **extra: object) -> str:
    operations = {"post": {"requestBody": {"content": {"application/json": {"schema": schema}}}}}
    return json.dumps({"openapi": "3.0.3", "paths": {path: operations}, **extra})


def test_no_state_between_documents(parser: OpenAPIParser) -> None:
    reference = {"$ref": "#/components/schemas/Payload"}
    first = parser.parse(
        _body_spec(
            "/first", reference, components={"schemas": {"Payload": {"type": "string"}}}
        ).replace('"post"', '"head": {}, "post"')
    )
    second = parser.parse(
        _body_spec("/second", reference, components={"schemas": {"Payload": {"type": "integer"}}})
    )
    paths = [[(e.method, e.path) for e in spec.endpoints] for spec in (first, second)]
    assert paths == [[("POST", "/first")], [("POST", "/second")]]
    first_body, second_body = first.endpoints[0].request_body, second.endpoints[0].request_body
    assert first_body is not None and first_body.schema.schema_type == "string"
    assert second_body is not None and second_body.schema.schema_type == "integer"
    assert len(first.warnings) == 1 and second.warnings == ()


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param("{broken json", id="syntax"),
        pytest.param('{"openapi": "3.0.3", "a": 1, "a": 2}', id="duplicate-key"),
        pytest.param(_body_spec("/x", {"$ref": "#/components/schemas/Payload"}), id="missing-ref"),
        pytest.param(_body_spec("/x", {"$ref": "#/x-value/%GG"}), id="bad-pointer"),
        pytest.param(
            "openapi: 3.0.3\npaths:\n  /x:\n    post:\n      requestBody:\n        content:\n"
            "          application/json:\n            schema:\n              enum: [&v [*v]]\n",
            id="enum-cycle",
        ),
    ],
)
def test_reusable_after_error(parser: OpenAPIParser, broken: str) -> None:
    with pytest.raises(InvalidOpenAPISpecError):
        parser.parse(broken)
    spec = parser.parse(_body_spec("/ok", {"type": "string", "enum": ["ok"]}))
    body = spec.endpoints[0].request_body
    assert body is not None and body.schema.enum == ("ok",)
    assert [(endpoint.method, endpoint.path) for endpoint in spec.endpoints] == [("POST", "/ok")]
