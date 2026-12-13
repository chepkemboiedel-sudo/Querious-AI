"""LLM query planner (TMP-09; US-03, US-12, RC-02, RC-06, RC-07; H1, H2, H4, H13).

Turns a plain-English question into a **draft** query plan. It is one of the two jobs the
LLM has (H1). The model is reached only through the provider interface
(``LLMProvider.complete_json(prompt, schema)``, H13), with the IR's JSON Schema as
``schema``. This module imports no model SDK and no executor: it runs nothing.

What the prompt may hold (H4, AR-3, POLICY D-1), and all it holds besides the fixed
instructions:

- table and column names and types, from ``schema_profile.llm_schema`` (no row values, no
  example values, no row counts);
- the active dataset's semantic-layer definitions (joins, terms and metrics, with the
  steward's descriptions), so terms in the question mean what the steward says (US-12);
- the user's question;
- when the user chose one meaning of an ambiguous question (TMP-16), that meaning as
  structured IR parts: names only, checked by the system before planning (RC-20);
- on a retry, the previous error: validator issues as their structured data (they carry
  names and types only, never filter values), or a database error with its literal values
  removed by :func:`strip_literals`. The retry loop itself is TMP-19.

The answer is parsed into the IR (``app.pipeline.ir``). Output that is not a valid plan
raises :class:`PlannerOutputError` with the IR's precise issues; it is never executed
(RC-02). A valid draft still goes to the validator (TMP-10) before anything is compiled.
Provider failures are raised as the provider's own :class:`~app.llm.provider.ProviderError`.

Every result and every :class:`PlannerOutputError` carries the model identifier and the
prompt version, for the audit record (RC-09). The prompt is built deterministically: the same
inputs always give the same prompt (RC-06).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, get_args

from app.llm import default_provider
from app.llm.provider import LLMProvider, ProviderError

# The planner is the pipeline module allowed to use app.llm (ARCHITECTURE Section 4), so the
# rest of the pipeline and the API get the provider types and the default provider from here.
__all__ = ["LLMProvider", "ProviderError", "default_provider", "plan_query", "build_prompt",
           "strip_literals", "PlannerResult", "PlannerOutputError", "PROMPT_VERSION"]
from app.pipeline.ir import (
    AggregateFunction,
    Filter,
    Measure,
    PlanIssue,
    PlanSchemaError,
    QueryPlan,
    TimeUnit,
    parse_plan,
    plan_json_schema,
)
from app.pipeline.schema_profile import TableProfile, llm_schema
from app.pipeline.validator import PlanValidationError
from app.semantic.loader import ActiveSemanticLayer

PROMPT_VERSION = "planner-v3"  # v2: the chosen "interpretation" (#26); v3: the allowed values (#92)

def kind_values(union: Any) -> list[str]:
    """The ``kind`` tags of a discriminated IR union (``Annotated[Union[...], Field(...)]``)."""
    return [get_args(member.model_fields["kind"].annotation)[0] for member in get_args(get_args(union)[0])]


def literal_values(literal: Any) -> list[str]:
    return list(get_args(literal))


def _one_of(values: list[str]) -> str:
    return ", ".join(f'"{v}"' for v in values)


# Taken from the IR models, so the prompt cannot drift from what the validator accepts (#92).
ALLOWED_VALUES = (
    f'Use only these values. A measure\'s "kind": {_one_of(kind_values(Measure))}. '
    f'An aggregate\'s "function": {_one_of(literal_values(AggregateFunction))}. '
    f'A filter\'s "kind": {_one_of(kind_values(Filter))}. '
    f'A relative date\'s "unit": {_one_of(literal_values(TimeUnit))}.'
)

INSTRUCTIONS = """\
You draft a query plan for a question about a dataset.
Answer with one JSON object that follows the given JSON Schema (the query plan, IR version 1).
Use only the tables and columns listed under "schema", with their names written exactly as listed.
Use only the joins, terms and metrics listed under "semantic_layer", by their exact names.
When the question uses a business term, use its definition from "semantic_layer", not your own.
If "interpretation" is present, the user chose that meaning of the question: use exactly its measure, grouping, time period and joins.
If "previous_error" is present, your last plan was refused for those reasons: fix them.
Do not write SQL.
""" + ALLOWED_VALUES


@dataclass(frozen=True)
class PlannerResult:
    """A draft plan, not yet validated, with what the audit record needs."""

    plan: QueryPlan
    model: str
    prompt_version: str


class PlannerOutputError(PlanSchemaError):
    """The model's answer is not a valid query plan. Nothing was executed.

    ``issues`` name each field and its problem (from the IR). ``model`` and
    ``prompt_version`` identify the attempt for the audit record.
    """

    def __init__(self, issues: list[PlanIssue], *, model: str, prompt_version: str):
        super().__init__(issues)
        self.model = model
        self.prompt_version = prompt_version


# --- literal removal for database errors (H4, ARCHITECTURE.md Section 8) -----------------

_QUOTED = re.compile(r"'(?:[^']|'')*'")
_NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])")


def strip_literals(message: str) -> str:
    """Replace quoted text and numbers in an error message with placeholders.

    ``Conversion Error: Could not convert string 'Jane' to INT32`` becomes
    ``Conversion Error: Could not convert string <value> to INT32``. Double-quoted
    identifiers (table and column names) are kept: they are schema metadata.
    """
    return _NUMBER.sub("<number>", _QUOTED.sub("<value>", message))


# --- the prompt --------------------------------------------------------------------------

def _semantic_definitions(semantic: ActiveSemanticLayer) -> dict[str, Any]:
    section = semantic.section
    return {
        "joins": [j.model_dump(mode="json") for j in section.joins],
        "terms": [t.model_dump(mode="json") for t in section.terms],
        "metrics": [m.model_dump(mode="json") for m in section.metrics],
    }


def _previous_error(error: PlanValidationError | PlanSchemaError | str) -> Any:
    if isinstance(error, PlanValidationError):
        return error.for_planner()
    if isinstance(error, PlanSchemaError):
        # IR issues name fields; a pydantic message can echo text the model wrote, so strip it.
        return [{"field": i.field, "problem": strip_literals(i.problem)} for i in error.issues]
    return strip_literals(error)


def build_prompt(
    question: str,
    tables: list[TableProfile],
    semantic: ActiveSemanticLayer,
    previous_error: PlanValidationError | PlanSchemaError | str | None = None,
    interpretation: dict[str, Any] | None = None,
) -> str:
    """The full prompt: the fixed instructions, then the allowed context as JSON (H4)."""
    context: dict[str, Any] = {
        "schema": llm_schema(tables),
        "semantic_layer": _semantic_definitions(semantic),
        "question": question,
    }
    if interpretation is not None:
        context["interpretation"] = interpretation
    if previous_error is not None:
        context["previous_error"] = _previous_error(previous_error)
    return INSTRUCTIONS + "\n\n" + json.dumps(context, ensure_ascii=False, indent=2, sort_keys=True)


# --- the planner -------------------------------------------------------------------------

def plan_query(
    question: str,
    tables: list[TableProfile],
    semantic: ActiveSemanticLayer,
    provider: LLMProvider,
    *,
    previous_error: PlanValidationError | PlanSchemaError | str | None = None,
    interpretation: dict[str, Any] | None = None,
) -> PlannerResult:
    """Ask the model, through ``provider``, for a draft plan for ``question``.

    ``interpretation`` is the meaning the user chose, if the question was ambiguous: the
    chosen alternative's IR parts (``Interpretation.model_dump``). Raises
    :class:`PlannerOutputError` if the answer is not a valid plan, and
    :class:`~app.llm.provider.ProviderError` if the call itself fails.
    """
    prompt = build_prompt(question, tables, semantic, previous_error, interpretation)
    answer = provider.complete_json(prompt, plan_json_schema())
    try:
        plan = parse_plan(answer)
    except PlanSchemaError as exc:
        raise PlannerOutputError(exc.issues, model=provider.model_name,
                                 prompt_version=PROMPT_VERSION) from None
    return PlannerResult(plan=plan, model=provider.model_name, prompt_version=PROMPT_VERSION)
