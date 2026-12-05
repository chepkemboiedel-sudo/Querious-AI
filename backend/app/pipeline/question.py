"""One question, one attempt: plan -> validate -> compile -> execute -> summary (TMP-14; Issue #23).

RC-03, RC-06, RC-09, RC-11, US-03; H3, H5, H10; AR-2, AR-7, AR-12.

This is the only path from the API to the pipeline. It reports its current stage through
``on_stage`` (understanding, planning, checking, running), and writes an audit event for
every step, including failures (H10):

- ``question`` with the dataset fingerprint;
- ``plan_attempt`` with the drafted plan (or ``None``), the model identifier and the prompt
  version, so every plan is stored and results can be reproduced (RC-06);
- ``compiled_query`` with the SQL, the resolved plan and the dates it used;
- ``execution`` with the result's metadata (never row values);
- ``check_result`` for each result check, run under the *running* stage;
- ``error`` with the stage and message whenever a step fails.

There is one attempt and no retry (the correction loop is TMP-19). Nothing waits for the
user between validation and execution. A failed run returns the reason and the stages that
were tried, and no number (H5).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from app.audit.events import (
    AuditStore,
    CheckResultEvent,
    CompiledQueryEvent,
    ErrorEvent,
    ExecutionEvent,
    PlanAttemptEvent,
    QuestionEvent,
)
from app.pipeline import loader
from app.pipeline.compiler import CompileError, CompiledQuery, compile_plan
from app.pipeline.executor import NoActiveDatasetError, QueryError, QueryResult, run_select
from app.pipeline.explain import explain_plan, summarize
from app.pipeline.planner import LLMProvider, PlannerOutputError, ProviderError, default_provider, plan_query
from app.pipeline.sql_gate import UnsafeSQLError
from app.pipeline.validator import PlanValidationError, ValidatedPlan, validate_plan

Stage = Literal["understanding", "planning", "checking", "running"]
STAGES: tuple[Stage, ...] = ("understanding", "planning", "checking", "running")

__all__ = ["Answer", "Failure", "Outcome", "ProviderFactory", "REASONS", "RESULT_CHECKS", "STAGES",
           "Stage", "default_provider", "run_question"]

ProviderFactory = Callable[[], LLMProvider]

ATTEMPT = 1  # one attempt only; the retry loop is TMP-19

# Fixed, plain-English failure reasons. They hold no values from the data or the error, so a
# failed response never carries a number (H5). The full error is in the audit log.
REASONS = {
    "no_dataset": "No dataset is loaded. Load the sample dataset or upload a CSV, then ask again.",
    "semantic_layer": "The business terms for this dataset could not be read, so nothing was run.",
    "provider": "The AI planning service did not answer, so nothing was run on your data.",
    "plan_invalid": "Querious could not turn your question into a plan it can check, so nothing was run.",
    "plan_rejected": "The plan for your question did not pass the checks, so nothing was run on your data.",
    "compile": "The checked plan could not be turned into a safe query, so nothing was run on your data.",
    "query": "The query did not finish on your data, so there is no answer to show.",
    "checks": "The result did not pass its checks, so there is no answer to show.",
}

#: A result check: gets the compiled query and the result, returns (name, passed, detail).
ResultCheck = Callable[[CompiledQuery, QueryResult], tuple[str, bool, str | None]]

#: Result checks run under the running stage. Empty until the base checks arrive (TMP-18).
RESULT_CHECKS: list[ResultCheck] = []


@dataclass(frozen=True)
class Answer:
    """What the browser gets for a finished run. No SQL and no raw plan (RC-13)."""

    status: Literal["answered", "empty"]
    headline: str | None
    summary: str | None
    message: str | None
    how_i_read: tuple[str, ...]
    plan_steps: tuple[str, ...]
    columns: tuple[str, ...]
    rows: list[tuple[Any, ...]]  # empty unless status is "answered" (H5, POLICY P-8)
    row_count: int
    truncated: bool


@dataclass(frozen=True)
class Failure:
    """Why the run stopped and what was tried. No number (H5)."""

    reason: str
    message: str
    stage: Stage
    tried: tuple[Stage, ...]


@dataclass
class Outcome:
    question_id: str
    answer: Answer | None = None
    failure: Failure | None = None
    stages: list[Stage] = field(default_factory=list)


def run_question(
    question_id: str,
    question: str,
    provider: LLMProvider | Callable[[], LLMProvider],
    *,
    audit: AuditStore | None = None,
    on_stage: Callable[[Stage], None] | None = None,
    today: dt.date | None = None,
) -> Outcome:
    """Run ``question`` once. ``provider`` may be a factory, so a missing key is audited too."""
    audit = audit or AuditStore()
    today = today or dt.date.today()
    outcome = Outcome(question_id)

    def stage(name: Stage) -> None:
        outcome.stages.append(name)
        if on_stage is not None:
            on_stage(name)

    def fail(name: Stage, reason: str, error: str) -> Outcome:
        audit.append(ErrorEvent(question_id=question_id, attempt=ATTEMPT, stage=name,
                                message=error or reason))
        outcome.failure = Failure(reason, REASONS[reason], name, tuple(outcome.stages))
        return outcome

    # --- understanding ------------------------------------------------------------------
    # PASS-THROUGH until TMP-16 (ambiguity check) and TMP-20 (capability gate / honest
    # failure) add behaviour here. It only reads the active dataset and records the question.
    stage("understanding")
    summary = loader.active_dataset()
    audit.append(QuestionEvent(question_id=question_id, question=question,
                               dataset_fingerprint=summary.fingerprint if summary else None))
    if summary is None:
        return fail("understanding", "no_dataset", "No active dataset.")
    try:
        semantic = loader.active_semantic_layer()
    except loader.DatasetError as exc:
        return fail("understanding", "semantic_layer", str(exc))

    # --- planning -----------------------------------------------------------------------
    stage("planning")
    try:
        model = provider if isinstance(provider, LLMProvider) else provider()
    except ProviderError as exc:
        return fail("planning", "provider", f"{exc.kind}: {exc}")
    try:
        drafted = plan_query(question, summary.tables, semantic, model)
    except PlannerOutputError as exc:
        audit.append(PlanAttemptEvent(question_id=question_id, attempt=ATTEMPT, plan=None,
                                      model=exc.model, prompt_version=exc.prompt_version))
        return fail("planning", "plan_invalid", str(exc))
    except ProviderError as exc:
        audit.append(PlanAttemptEvent(question_id=question_id, attempt=ATTEMPT, plan=None,
                                      model=model.model_name))
        return fail("planning", "provider", f"{exc.kind}: {exc}")
    audit.append(PlanAttemptEvent(question_id=question_id, attempt=ATTEMPT,
                                  plan=drafted.plan.model_dump(mode="json"),
                                  model=drafted.model, prompt_version=drafted.prompt_version))

    # --- checking -----------------------------------------------------------------------
    stage("checking")
    try:
        validated: ValidatedPlan = validate_plan(drafted.plan, summary.tables, semantic)
    except PlanValidationError as exc:
        return fail("checking", "plan_rejected", str(exc))
    try:
        compiled = compile_plan(validated, semantic, today=today)
    except (CompileError, UnsafeSQLError) as exc:
        return fail("checking", "compile", str(exc))
    audit.append(CompiledQueryEvent(
        question_id=question_id, attempt=ATTEMPT, sql=compiled.sql,
        plan=compiled.plan.model_dump(mode="json"), today=compiled.today.isoformat(),
        resolved_dates=[{"source": d.source, "last": d.last, "unit": d.unit,
                         "start": d.start.isoformat(), "end": d.end.isoformat()}
                        for d in compiled.resolved_dates],
        semantic_version=compiled.semantic_version,
    ))

    # --- running (no confirmation step before this) ------------------------------------------
    stage("running")
    try:
        result = run_select(compiled.sql)
    except (QueryError, UnsafeSQLError, NoActiveDatasetError) as exc:
        return fail("running", "query", str(exc))
    audit.append(ExecutionEvent(question_id=question_id, attempt=ATTEMPT,
                                columns=list(result.columns), row_count=result.row_count,
                                truncated=result.truncated, elapsed_ms=result.elapsed_ms))
    failed = []
    for check in RESULT_CHECKS:
        name, passed, detail = check(compiled, result)
        audit.append(CheckResultEvent(question_id=question_id, attempt=ATTEMPT, check=name,
                                      passed=passed, detail=detail))
        if not passed:
            failed.append(name)
    if failed:
        return fail("running", "checks", "Failed result checks: " + ", ".join(failed))

    explanation = explain_plan(validated, compiled)
    text = summarize(validated, compiled, result)
    answered = text.status == "answered"
    outcome.answer = Answer(
        status="answered" if answered else "empty",
        headline=text.headline,
        summary=text.summary,
        message=text.message,
        how_i_read=explanation.how_i_read,
        plan_steps=explanation.plan_steps,
        columns=result.columns,
        rows=result.rows if answered else [],
        row_count=result.row_count if answered else 0,
        truncated=result.truncated,
    )
    return outcome
