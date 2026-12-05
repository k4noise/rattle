import json

import pytest

from rattle._schema_values import SchemaValues, ValueLimits
from rattle.exceptions import GenerationLimitError, NoExampleError, UnsupportedSchemaError
from rattle.models import JSONValue, SchemaSpec


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (SchemaSpec(schema_type="string", min_length=2, max_length=3), "aa"),
        (SchemaSpec(schema_type="integer", minimum=0.2, maximum=2.8), 1),
        (SchemaSpec(schema_type="integer", minimum=2**100 + 1), 2**100 + 1),
        (SchemaSpec(schema_type="number", minimum=0.25, maximum=0.75), 0.25),
        (SchemaSpec(schema_type="number", maximum=-3), -3),
        (SchemaSpec(schema_type="boolean"), False),
        (SchemaSpec(schema_type="null"), None),
        (SchemaSpec(), None),
        (SchemaSpec(schema_type="array", items=SchemaSpec(schema_type="string")), ["a"]),
        (
            SchemaSpec(schema_type="object", required_fields=frozenset({"missing"})),
            {"missing": None},
        ),
        (SchemaSpec(schema_type="boolean", enum=(1, True)), True),
        (SchemaSpec(schema_type="integer", enum=(True, 1.0)), 1.0),
        (SchemaSpec(schema_type="string", minimum=10, maximum=1), "a"),
        (SchemaSpec(schema_type="integer", min_length=5, max_length=1), 0),
        (SchemaSpec(schema_type="integer", minimum=2, maximum=1, nullable=True), None),
        (SchemaSpec(minimum=2, maximum=1, min_length=5, max_length=1), None),
        (SchemaSpec(schema_type="array", items=SchemaSpec(schema_type="integer", enum=("x",))), []),
    ],
)
def test_values_match_schema(schema: SchemaSpec, expected: object) -> None:
    values = SchemaValues(ValueLimits())
    actual = values.build(schema)
    assert type(actual) is type(expected)
    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)
    assert values.matches(schema, actual)


@pytest.mark.parametrize(
    "schema",
    [
        SchemaSpec(schema_type="integer", minimum=1, maximum=0),
        SchemaSpec(schema_type="integer", minimum=0.1, maximum=0.9),
        SchemaSpec(schema_type="string", min_length=3, max_length=2),
        SchemaSpec(schema_type="boolean", enum=(0, 1)),
        SchemaSpec(schema_type="integer", enum=(True, "abc")),
        SchemaSpec(schema_type="string", nullable=True, enum=(1,)),
    ],
)
def test_unsatisfiable(schema: SchemaSpec) -> None:
    with pytest.raises(NoExampleError):
        SchemaValues(ValueLimits()).build(schema)


def test_enum_filtered() -> None:
    first: JSONValue = {"flag": 1}
    second: JSONValue = {"flag": True}
    schema = SchemaSpec(
        schema_type="object",
        enum=(first, second),
        properties={"flag": SchemaSpec(schema_type="boolean")},
    )
    result = SchemaValues(ValueLimits()).build(schema)
    assert isinstance(result, dict)
    assert result["flag"] is True


def test_impossible_properties() -> None:
    child = SchemaSpec(schema_type="integer", enum=("abc",))
    schema = SchemaSpec(schema_type="object", properties={"optional": child})
    assert SchemaValues(ValueLimits()).build(schema) == {}
    schema.properties["required"] = child
    required = SchemaSpec(
        schema_type="object", properties=schema.properties, required_fields=frozenset({"required"})
    )
    with pytest.raises(NoExampleError):
        SchemaValues(ValueLimits()).build(required)


@pytest.mark.parametrize(
    "schema",
    [SchemaSpec(pattern=".*"), SchemaSpec(fmt="email"), SchemaSpec(is_recursive=True)],
)
def test_unsupported_features(schema: SchemaSpec) -> None:
    with pytest.raises(UnsupportedSchemaError):
        SchemaValues(ValueLimits()).build(schema)


@pytest.mark.parametrize("value", [{"name": "abc"}, {}])
def test_unsupported_under_enum(value: JSONValue) -> None:
    schema = SchemaSpec(
        schema_type="object",
        enum=(value,),
        properties={"name": SchemaSpec(schema_type="string", pattern="^z+$")},
    )
    with pytest.raises(UnsupportedSchemaError, match="pattern"):
        SchemaValues(ValueLimits()).build(schema)


@pytest.mark.parametrize("value", ["a" * 100, ["a" * 100], {"a" * 100: 1}, {"x": {"y": "aa"}}])
def test_enum_string_limit(value: JSONValue) -> None:
    with pytest.raises(GenerationLimitError, match="длина строки"):
        SchemaValues(ValueLimits(max_string_length=1)).build(SchemaSpec(enum=(value,)))


def test_schema_cycle() -> None:
    schema = SchemaSpec(schema_type="object")
    schema.properties["self"] = schema
    with pytest.raises(GenerationLimitError, match="глубина"):
        SchemaValues(ValueLimits()).build(schema)


@pytest.mark.parametrize(
    ("limits", "schema"),
    [
        (ValueLimits(max_nodes=1), SchemaSpec()),
        (ValueLimits(max_string_length=2), SchemaSpec(schema_type="string", min_length=3)),
        (ValueLimits(max_depth=0), SchemaSpec(schema_type="array", items=SchemaSpec())),
        (
            ValueLimits(max_nodes=20),
            SchemaSpec(
                schema_type="object", required_fields=frozenset(f"field{i}" for i in range(100))
            ),
        ),
        (
            ValueLimits(max_depth=0),
            SchemaSpec(schema_type="object", required_fields=frozenset({"x"})),
        ),
    ],
)
def test_limits(limits: ValueLimits, schema: SchemaSpec) -> None:
    with pytest.raises(GenerationLimitError):
        SchemaValues(limits).build(schema)


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [(True, 1, False), (False, 0.0, False), (1, 1.0, True), ({"x": [True]}, {"x": [1]}, False)],
)
def test_enum_equality(left: JSONValue, right: JSONValue, expected: bool) -> None:
    assert SchemaValues(ValueLimits()).equal(left, right) is expected
