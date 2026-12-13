"""Issue #92: the response schema is sent in the JSON Schema subset Gemini enforces.

Gemini ignores ``const`` and ``discriminator``, so a plan's ``kind`` reached the model as a free
string and it invented values ("range", "aggregation", "measure"). The provider now sends
``const`` as a one-value ``enum`` and drops ``discriminator``. Validation is unchanged (H2).
No network (AR-11): a fake transport records what would be sent.
"""

from __future__ import annotations

import copy
import json

import pytest

from app.llm.gemini import GeminiProvider, HttpResponse, gemini_schema
from app.pipeline.ambiguity import response_json_schema
from app.pipeline.ir import plan_json_schema

REAL_SCHEMAS = {"planner": plan_json_schema, "ambiguity": response_json_schema}


def _walk(node, path="$"):
    """Yield (path, dict) for every schema object, skipping name maps' keys as keywords."""
    if isinstance(node, list):
        for i, item in enumerate(node):
            yield from _walk(item, f"{path}[{i}]")
    elif isinstance(node, dict):
        yield path, node
        for key, value in node.items():
            if key in ("properties", "$defs") and isinstance(value, dict):
                for name, sub in value.items():
                    yield from _walk(sub, f"{path}.{key}.{name}")
            else:
                yield from _walk(value, f"{path}.{key}")


def _consts(schema) -> list[tuple[str, object]]:
    return [(path, node["const"]) for path, node in _walk(schema) if "const" in node]


@pytest.mark.parametrize("name", sorted(REAL_SCHEMAS))
def test_the_real_schemas_had_const_and_discriminator(name) -> None:
    """Guards the premise: if pydantic stops emitting these, this test says so."""
    original = REAL_SCHEMAS[name]()
    assert _consts(original)
    assert any("discriminator" in node for _, node in _walk(original))


@pytest.mark.parametrize("name", sorted(REAL_SCHEMAS))
def test_every_const_becomes_a_one_value_enum_and_no_discriminator_is_left(name) -> None:
    original = REAL_SCHEMAS[name]()
    sent = gemini_schema(original)
    assert not _consts(sent)
    assert not any("discriminator" in node for _, node in _walk(sent))
    sent_nodes = dict(_walk(sent))
    for path, value in _consts(original):
        if isinstance(value, str):
            assert sent_nodes[path]["enum"] == [value], path
        else:  # e.g. ir_version: dropped, not sent as a number enum; validation still checks it
            assert "enum" not in sent_nodes[path] and "const" not in sent_nodes[path], path


@pytest.mark.parametrize("name", sorted(REAL_SCHEMAS))
def test_the_kind_tags_are_enforced_as_enums(name) -> None:
    sent = json.dumps(gemini_schema(REAL_SCHEMAS[name]()))
    for kind in ("aggregate", "metric", "term", "between", "relative_date"):
        assert f'"enum": ["{kind}"]' in sent
    if name == "planner":
        for kind in ("compare", "in"):
            assert f'"enum": ["{kind}"]' in sent


def test_the_callers_schema_is_not_changed() -> None:
    original = plan_json_schema()
    kept = copy.deepcopy(original)
    gemini_schema(original)
    assert original == kept


def test_a_property_named_const_or_discriminator_is_kept() -> None:
    schema = {"type": "object", "properties": {"const": {"type": "string"}, "discriminator": {"const": "x"}},
              "$defs": {"const": {"type": "integer"}}}
    sent = gemini_schema(schema)
    assert sent["properties"]["const"] == {"type": "string"}
    assert sent["properties"]["discriminator"] == {"enum": ["x"]}
    assert sent["$defs"]["const"] == {"type": "integer"}


def test_no_number_enum_is_sent() -> None:
    """The plan's ir_version is const 1; a number enum might make Gemini refuse every call."""
    sent = gemini_schema(plan_json_schema())
    for _, node in _walk(sent):
        assert all(isinstance(v, str) for v in node.get("enum", [])), node
    assert sent["properties"]["ir_version"].get("type") == "integer"


def test_data_values_are_copied_unchanged() -> None:
    schema = {"type": "object", "default": {"const": "a", "discriminator": {}}, "examples": [{"const": 1}],
              "enum": [{"const": 2}]}
    assert gemini_schema(schema) == schema


def test_everything_else_is_kept() -> None:
    schema = {"type": "object", "properties": {"x": {"type": "integer", "minimum": 0}},
              "required": ["x"], "additionalProperties": False,
              "anyOf": [{"$ref": "#/$defs/A"}], "$defs": {"A": {"type": "string", "enum": ["a", "b"]}}}
    assert gemini_schema(schema) == schema


class _Fake:
    def __init__(self):
        self.bodies = []

    def __call__(self, url, headers, body, timeout):
        self.bodies.append(json.loads(body))
        return HttpResponse(200, json.dumps(
            {"candidates": [{"content": {"parts": [{"text": '{"x": 1}'}]}}]}).encode())


def test_the_provider_sends_the_adapted_schema() -> None:
    fake = _Fake()
    provider = GeminiProvider("test-key", "gemini-test", transport=fake)
    provider.complete_json("hello", plan_json_schema())
    sent = fake.bodies[0]["generationConfig"]["responseJsonSchema"]
    assert sent == gemini_schema(plan_json_schema())
    assert not _consts(sent)


# --- step 2: the prompts list the allowed values, taken from the IR ----------------------

from typing import get_args  # noqa: E402

from app.pipeline import ambiguity, planner  # noqa: E402
from app.pipeline.ir import (  # noqa: E402
    AggregateFunction,
    AggregateMeasure,
    BetweenFilter,
    CompareFilter,
    InFilter,
    MetricMeasure,
    RelativeDateFilter,
    TermMeasure,
    TimeUnit,
)


def _tags(*models) -> list[str]:
    return [get_args(m.model_fields["kind"].annotation)[0] for m in models]


def test_the_prompt_versions_are_bumped() -> None:
    assert planner.PROMPT_VERSION == "planner-v3"
    assert ambiguity.PROMPT_VERSION == "ambiguity-v2"


def test_the_planner_prompt_lists_every_allowed_value_from_the_ir() -> None:
    text = planner.INSTRUCTIONS
    for value in (_tags(AggregateMeasure, MetricMeasure, TermMeasure)
                  + _tags(CompareFilter, InFilter, BetweenFilter, RelativeDateFilter)
                  + list(get_args(AggregateFunction)) + list(get_args(TimeUnit))):
        assert f'"{value}"' in text, value
    assert planner.kind_values(planner.Filter) == ["compare", "in", "between", "relative_date"]


def test_the_ambiguity_prompt_lists_every_allowed_value_from_the_ir() -> None:
    text = ambiguity.INSTRUCTIONS
    for value in (_tags(AggregateMeasure, MetricMeasure, TermMeasure) + _tags(BetweenFilter, RelativeDateFilter)
                  + list(get_args(AggregateFunction)) + list(get_args(TimeUnit))):
        assert f'"{value}"' in text, value
    assert '"compare"' not in text  # a time period is only between or relative_date


def test_the_invented_tags_seen_in_the_real_run_are_not_offered() -> None:
    for text in (planner.INSTRUCTIONS, ambiguity.INSTRUCTIONS):
        for invented in ('"range"', '"aggregation"', '"measure"'):
            assert invented not in text
