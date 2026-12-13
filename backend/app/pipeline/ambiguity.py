"""Ambiguity check with schema-valid alternatives (TMP-16; Issue #26).

US-04, RC-20, DD-06, RISK-01; H1, H4, H7, H9, H13; AR-3, AR-11; POLICY P-2.

The first pipeline step, and one of the two jobs the LLM has (H1): deciding whether a
question has more than one reasonable meaning. The model is reached only through the provider
interface (``LLMProvider.complete_json(prompt, schema)``, H13). The prompt holds exactly what
the planner's may hold (H4, AR-3): table and column names and types, the active dataset's
semantic-layer definitions, and the question. Never row values, example values or results.

**What the model returns.** ``ambiguous`` and, when true, up to three alternatives. Each
alternative is a structured :class:`Interpretation` built from IR parts: one measure, its
grouping columns, an optional time period (an absolute date range or "the last n units"), the
source table and the declared joins it needs. The model writes no user-facing text.

**What the system checks (RC-20).** Each alternative becomes a small query plan and goes
through the same validator as every plan (columns exist, terms, metrics and joins are
declared, numeric measures are numeric) plus one rule of its own: a time period must be on a
date column. It is then compiled, without running anything, so relative periods resolve to
dates. An alternative that fails any of this is dropped and never shown; its issues go to the
audit log. Duplicate meanings are dropped too. The descriptions shown to the user are built
from the checked plan by templates (:func:`~app.pipeline.explain.describe_interpretation`;
H1, H9).

**The outcome.** The user is asked to choose (H7, P-2) only when at least two schema-valid,
distinct meanings remain; at most three are shown. With fewer, there is not more than one
meaning the data can answer, so the question goes on to planning as asked: the planner and
validator handle it as before.

**The choice.** :func:`revalidate` checks the chosen meaning again against the dataset and
semantic layer active *at selection time*, before planning (RC-20). Nothing in this module
opens the dataset or runs a query.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import Annotated, Any, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.llm.provider import LLMProvider, ProviderError
from app.pipeline.compiler import CompileError, compile_plan
from app.pipeline.explain import InterpretationText, describe_interpretation
from app.pipeline.ir import (
    BetweenFilter,
    ColumnRef,
    Measure,
    Name,
    AggregateFunction,
    PlanSchemaError,
    QueryPlan,
    TimeUnit,
    RelativeDateFilter,
    parse_plan,
)
from app.pipeline.planner import kind_values, literal_values
from app.pipeline.schema_profile import TableProfile, llm_schema
from app.pipeline.sql_gate import UnsafeSQLError
from app.pipeline.validator import PlanValidationError, ValidatedPlan, validate_plan
from app.semantic.loader import DATE_TYPES, ActiveSemanticLayer

__all__ = ["AmbiguityCheck", "AmbiguityOutputError", "Alternative", "Interpretation", "LLMProvider",
           "ProviderError", "PROMPT_VERSION", "MAX_ALTERNATIVES", "build_prompt", "check_ambiguity",
           "response_json_schema", "revalidate"]

PROMPT_VERSION = "ambiguity-v2"  # v2: the allowed values (#92)
MAX_ALTERNATIVES = 3
MIN_ALTERNATIVES = 2

INSTRUCTIONS = """\
You check whether a question about a dataset has more than one reasonable meaning.
Answer with one JSON object that follows the given JSON Schema.
If the question has one reasonable meaning, set "ambiguous" to false and give no alternatives.
If its measure, grouping or time period could reasonably be read in more than one way, set "ambiguous" to true and give two or three alternatives, each a different meaning.
A word in the question that matches no column, term or metric exactly may be read as different listed columns, terms or metrics in different alternatives.
Each alternative names one measure, its grouping columns and its time period (or none), using only the tables and columns listed under "schema" and the joins, terms and metrics listed under "semantic_layer", by their exact names.
Do not write SQL. Do not write explanations.
"""


# --- one alternative: IR parts only ------------------------------------------------------

TimePeriod = Annotated[Union[BetweenFilter, RelativeDateFilter], Field(discriminator="kind")]

# Taken from the IR models, so the prompt cannot drift from what the validator accepts (#92).
INSTRUCTIONS += (
    "Use only these values. A measure's \"kind\": "
    + ", ".join(f'"{v}"' for v in kind_values(Measure))
    + ". An aggregate's \"function\": " + ", ".join(f'"{v}"' for v in literal_values(AggregateFunction))
    + ". A time period's \"kind\": " + ", ".join(f'"{v}"' for v in kind_values(TimePeriod))
    + ". A relative date's \"unit\": " + ", ".join(f'"{v}"' for v in literal_values(TimeUnit)) + "."
)


class Interpretation(BaseModel):
    """One meaning of the question, as IR parts. No text for the user, no SQL."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_table: Name
    joins: list[Name] = Field(default_factory=list)
    measure: Measure
    group_by: list[ColumnRef] = Field(default_factory=list)
    time_period: TimePeriod | None = None

    def as_plan(self) -> QueryPlan:
        """The meaning as a query plan, so the validator can check it. Raises ``PlanSchemaError``."""
        return parse_plan({
            "ir_version": 1,
            "source_table": self.source_table,
            "joins": list(self.joins),
            "aggregations": [self.measure.model_dump(mode="json")],
            "group_by": [ref.model_dump(mode="json") for ref in self.group_by],
            "filters": [self.time_period.model_dump(mode="json", exclude_none=True)]
            if self.time_period is not None else [],
        })


def response_json_schema() -> dict[str, Any]:
    """The JSON Schema of the model's answer, for ``complete_json(prompt, schema)``."""
    item = Interpretation.model_json_schema()
    defs = item.pop("$defs", {})
    return {
        "title": "AmbiguityCheck v1",
        "type": "object",
        "properties": {
            "ambiguous": {"type": "boolean"},
            "alternatives": {"type": "array", "maxItems": MAX_ALTERNATIVES, "items": item},
        },
        "required": ["ambiguous", "alternatives"],
        "additionalProperties": False,
        "$defs": defs,
    }


# --- results -----------------------------------------------------------------------------

@dataclass(frozen=True)
class Alternative:
    """A checked meaning that may be shown. ``text`` is built by templates from ``validated``."""

    id: int
    interpretation: Interpretation
    text: InterpretationText

    def for_audit(self) -> dict[str, Any]:
        return {"id": self.id, "interpretation": self.interpretation.model_dump(mode="json"),
                "measure": self.text.measure, "grouping": self.text.grouping,
                "time_period": self.text.time_period}


@dataclass(frozen=True)
class AmbiguityCheck:
    """The check's outcome. ``ambiguous`` is true only when the user must choose (2-3 meanings).

    ``model_flagged`` is the model's own ``ambiguous`` answer, kept as given, so the evaluation
    can measure how often the model flags ambiguity (US-13). It decides nothing by itself.
    """

    ambiguous: bool
    model_flagged: bool
    alternatives: tuple[Alternative, ...]
    rejected: tuple[dict[str, Any], ...]  # each dropped alternative's issues, for the audit log
    model: str
    prompt_version: str


class AmbiguityOutputError(ValueError):
    """The model's answer is not an ambiguity check result. Nothing was run."""

    def __init__(self, problem: str, *, model: str):
        super().__init__(problem)
        self.model = model
        self.prompt_version = PROMPT_VERSION


# --- the prompt --------------------------------------------------------------------------

def _semantic_definitions(semantic: ActiveSemanticLayer) -> dict[str, Any]:
    section = semantic.section
    return {
        "joins": [j.model_dump(mode="json") for j in section.joins],
        "terms": [t.model_dump(mode="json") for t in section.terms],
        "metrics": [m.model_dump(mode="json") for m in section.metrics],
    }


def build_prompt(question: str, tables: list[TableProfile], semantic: ActiveSemanticLayer) -> str:
    """The fixed instructions, then the allowed context as JSON (H4). Deterministic (RC-06)."""
    context = {
        "schema": llm_schema(tables),
        "semantic_layer": _semantic_definitions(semantic),
        "question": question,
    }
    return INSTRUCTIONS + "\n\n" + json.dumps(context, ensure_ascii=False, indent=2, sort_keys=True)


# --- checking one alternative (RC-20) ----------------------------------------------------

@dataclass(frozen=True)
class _Checked:
    validated: ValidatedPlan | None
    text: InterpretationText | None
    issues: list[dict[str, Any]]


def _check(interpretation: Interpretation, tables: list[TableProfile],
           semantic: ActiveSemanticLayer, today: dt.date) -> _Checked:
    try:
        validated = validate_plan(interpretation.as_plan(), tables, semantic)
    except PlanSchemaError as exc:
        return _Checked(None, None, [{"field": i.field, "code": "invalid_plan", "problem": i.problem}
                                     for i in exc.issues])
    except PlanValidationError as exc:
        return _Checked(None, None, [i.model_dump() for i in exc.issues])
    period = interpretation.time_period
    if period is not None:
        types = {(t.name, c.name): c.type for t in tables for c in t.columns}
        column_type = types.get((period.column.table, period.column.column), "")
        if column_type.upper() not in DATE_TYPES:
            return _Checked(None, None, [{
                "field": "time_period.column", "code": "unsupported_operation",
                "item": period.column.column,
                "problem": f"a time period needs a date column, and '{period.column.column}' is "
                           f"{column_type or 'unknown'}"}])
    try:
        compiled = compile_plan(validated, semantic, today=today)  # compiles only; runs nothing
    except (CompileError, UnsafeSQLError) as exc:
        return _Checked(None, None, [{"field": "(plan)", "code": "compile", "problem": str(exc)}])
    return _Checked(validated, describe_interpretation(validated, compiled), [])


def revalidate(interpretation: Interpretation, tables: list[TableProfile],
               semantic: ActiveSemanticLayer, *, today: dt.date) -> list[dict[str, Any]]:
    """Check a chosen meaning again before planning (RC-20). Returns its issues; empty if valid."""
    return _check(interpretation, tables, semantic, today).issues


# --- the check ---------------------------------------------------------------------------

def check_ambiguity(
    question: str,
    tables: list[TableProfile],
    semantic: ActiveSemanticLayer,
    provider: LLMProvider,
    *,
    today: dt.date,
) -> AmbiguityCheck:
    """Ask the model, through ``provider``, whether ``question`` has more than one meaning.

    Raises :class:`AmbiguityOutputError` if the answer has no ``ambiguous`` flag, and the
    provider's :class:`ProviderError` if the call fails. Runs nothing on the data.
    """
    answer = provider.complete_json(build_prompt(question, tables, semantic), response_json_schema())
    flag = answer.get("ambiguous") if isinstance(answer, dict) else None
    raw = answer.get("alternatives", []) if isinstance(answer, dict) else None
    if not isinstance(flag, bool) or not isinstance(raw, list):
        raise AmbiguityOutputError(
            "the answer needs 'ambiguous' (true or false) and a list of 'alternatives'",
            model=provider.model_name)

    kept: list[tuple[Interpretation, InterpretationText]] = []
    seen: set[str] = set()
    rejected: list[dict[str, Any]] = []
    for index, item in enumerate(raw if flag else []):
        try:
            interpretation = Interpretation.model_validate(item)
        except ValidationError as exc:
            rejected.append({"index": index, "issues": [
                {"field": ".".join(str(p) for p in e["loc"]) or "(alternative)", "code": "invalid_plan",
                 "problem": e["msg"]}
                for e in exc.errors(include_url=False, include_input=False, include_context=False)]})
            continue
        checked = _check(interpretation, tables, semantic, today)
        if checked.issues:
            rejected.append({"index": index, "issues": checked.issues})
            continue
        key = checked.validated.plan.model_dump_json()  # the same meaning, written twice
        if key in seen:
            rejected.append({"index": index, "issues": [
                {"field": "(alternative)", "code": "duplicate", "problem": "the same meaning as an earlier one"}]})
            continue
        seen.add(key)
        kept.append((interpretation, checked.text))

    shown = kept[:MAX_ALTERNATIVES] if len(kept) >= MIN_ALTERNATIVES else []
    return AmbiguityCheck(
        ambiguous=bool(shown),
        model_flagged=flag,
        alternatives=tuple(Alternative(i, interp, text) for i, (interp, text) in enumerate(shown, start=1)),
        rejected=tuple(rejected),
        model=provider.model_name,
        prompt_version=PROMPT_VERSION,
    )
