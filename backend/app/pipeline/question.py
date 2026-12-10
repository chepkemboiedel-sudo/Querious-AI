"""One question, one attempt: clarify -> plan -> validate -> compile -> execute -> summary.

TMP-14 (Issue #23) and TMP-16 (Issue #26). RC-03, RC-06, RC-09, RC-11, RC-20, US-03, US-04;
H3, H5, H7, H10; AR-2, AR-7, AR-12.

This is the only path from the API to the pipeline. It reports its current stage through
``on_stage`` (understanding, planning, checking, running), and writes an audit event for
every step, including failures (H10):

- ``question`` with the dataset fingerprint;
- ``clarification`` with the ambiguity check's outcome: the schema-valid alternatives shown,
  and the issues of any dropped (TMP-16);
- ``clarification_choice`` with the user's choice and its revalidation;
- ``plan_attempt`` with the drafted plan (or ``None``), the model identifier and the prompt
  version, so every plan is stored and results can be reproduced (RC-06);
- ``compiled_query`` with the SQL, the resolved plan and the dates it used;
- ``execution`` with the result's metadata (never row values);
- ``check_result`` for each result check, run under the *running* stage;
- ``error`` with the stage and message whenever a step fails.

**Clarification (H7, RC-20, P-2).** The understanding stage asks the ambiguity check
(:mod:`app.pipeline.ambiguity`) whether the question has more than one meaning. If it does,
:func:`run_question` stops with :attr:`Outcome.clarification` set and *nothing has run*: no
plan, no query. :func:`continue_question` takes the user's choice, revalidates it against the
dataset and semantic layer active then, records it, and only then plans with that meaning.
"None of these, rephrase" (no choice) runs nothing.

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
    ClarificationChoiceEvent,
    ClarificationEvent,
    CompiledQueryEvent,
    ErrorEvent,
    ExecutionEvent,
    PlanAttemptEvent,
    QuestionEvent,
)
from app.pipeline import loader
from app.pipeline.ambiguity import Alternative, AmbiguityOutputError, check_ambiguity, revalidate
from app.pipeline.checks import CheckOutcome, run_base_checks
from app.pipeline.compiler import CompileError, CompiledQuery, compile_plan
from app.pipeline.executor import NoActiveDatasetError, QueryError, QueryResult, run_select
from app.pipeline.explain import explain_plan, summarize
from app.pipeline.planner import LLMProvider, PlannerOutputError, ProviderError, default_provider, plan_query
from app.pipeline.sql_gate import UnsafeSQLError
from app.pipeline.validator import PlanValidationError, ValidatedPlan, validate_plan

Stage = Literal["understanding", "planning", "checking", "running"]
STAGES: tuple[Stage, ...] = ("understanding", "planning", "checking", "running")

__all__ = ["Answer", "Clarification", "Failure", "Outcome", "ProviderFactory", "REASONS",
           "RESULT_CHECKS", "STAGES", "Stage", "continue_question", "default_provider", "run_question"]

ProviderFactory = Callable[[], LLMProvider]

ATTEMPT = 1  # one attempt only; the retry loop is TMP-19

# Fixed, plain-English failure reasons. They hold no values from the data or the error, so a
# failed response never carries a number (H5). The full error is in the audit log.
REASONS = {
    "no_dataset": "No dataset is loaded. Load the sample dataset or upload a CSV, then ask again.",
    "semantic_layer": "The business terms for this dataset could not be read, so nothing was run.",
    "provider": "The AI planning service did not answer, so nothing was run on your data.",
    "ambiguity": "Querious could not check whether your question has more than one meaning, so "
                 "nothing was run.",
    "rephrase": "No meaning was chosen, so nothing was run. Rephrase your question and ask again.",
    "choice_invalid": "The meaning you chose no longer fits the loaded data, so nothing was run. "
                      "Ask your question again.",
    "plan_invalid": "Querious could not turn your question into a plan it can check, so nothing was run.",
    "plan_rejected": "The plan for your question did not pass the checks, so nothing was run on your data.",
    "compile": "The checked plan could not be turned into a safe query, so nothing was run on your data.",
    "query": "The query did not finish on your data, so there is no answer to show.",
    "checks": "The result did not pass its checks, so there is no answer to show.",
}

#: The result checks, run under the running stage: the base checks (TMP-18, Issue #28). Each
#: returns one outcome; only ``failed`` blocks the answer, and nothing here retries (TMP-19).
ResultChecks = Callable[[ValidatedPlan, CompiledQuery, QueryResult], list[CheckOutcome]]
RESULT_CHECKS: ResultChecks = run_base_checks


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
    # The meaning the user chose on the Clarify screen, if there was a choice (Issue #27): its
    # templated measure, grouping and time period (H9), for "How I read your question".
    chosen_meaning: dict[str, str | None] | None = None


@dataclass(frozen=True)
class Failure:
    """Why the run stopped and what was tried. No number (H5)."""

    reason: str
    message: str
    stage: Stage
    tried: tuple[Stage, ...]


@dataclass(frozen=True)
class Clarification:
    """The question has more than one meaning: the 2-3 checked alternatives to choose from.

    Nothing has run. ``dataset_fingerprint`` is the dataset they were checked against.
    """

    alternatives: tuple[Alternative, ...]
    dataset_fingerprint: str

    def find(self, choice: int) -> Alternative | None:
        return next((a for a in self.alternatives if a.id == choice), None)


@dataclass
class Outcome:
    question_id: str
    answer: Answer | None = None
    failure: Failure | None = None
    clarification: Clarification | None = None
    stages: list[Stage] = field(default_factory=list)


class _Run:
    """The shared steps of one run: stage reporting, failures and the plan-to-answer path."""

    def __init__(self, question_id: str, audit: AuditStore | None,
                 on_stage: Callable[[Stage], None] | None, today: dt.date | None):
        self.question_id = question_id
        self.audit = audit or AuditStore()
        self.on_stage = on_stage
        self.today = today or dt.date.today()
        self.outcome = Outcome(question_id)
        self.chosen_meaning: dict[str, str | None] | None = None

    def stage(self, name: Stage) -> None:
        self.outcome.stages.append(name)
        if self.on_stage is not None:
            self.on_stage(name)

    def fail(self, name: Stage, reason: str, error: str | None) -> Outcome:
        """Stop with ``reason``. ``error`` is audited; ``None`` means nothing went wrong to record."""
        if error is not None:
            self.audit.append(ErrorEvent(question_id=self.question_id, attempt=ATTEMPT, stage=name,
                                         message=error or reason))
        self.outcome.failure = Failure(reason, REASONS[reason], name, tuple(self.outcome.stages))
        return self.outcome

    def provider(self, name: Stage, provider: LLMProvider | Callable[[], LLMProvider]) -> LLMProvider | Outcome:
        try:
            return provider if isinstance(provider, LLMProvider) else provider()
        except ProviderError as exc:
            return self.fail(name, "provider", f"{exc.kind}: {exc}")

    def plan_and_run(self, question: str, summary: Any, semantic: Any, model: LLMProvider,
                     interpretation: dict[str, Any] | None) -> Outcome:
        question_id, audit, fail = self.question_id, self.audit, self.fail

        # --- planning -------------------------------------------------------------------
        self.stage("planning")
        try:
            drafted = plan_query(question, summary.tables, semantic, model, interpretation=interpretation)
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

        # --- checking -------------------------------------------------------------------
        self.stage("checking")
        try:
            validated: ValidatedPlan = validate_plan(drafted.plan, summary.tables, semantic)
        except PlanValidationError as exc:
            return fail("checking", "plan_rejected", str(exc))
        try:
            compiled = compile_plan(validated, semantic, today=self.today)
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

        # --- running (no confirmation step before this) --------------------------------------
        self.stage("running")
        try:
            result = run_select(compiled.sql)
        except (QueryError, UnsafeSQLError, NoActiveDatasetError) as exc:
            return fail("running", "query", str(exc))
        audit.append(ExecutionEvent(question_id=question_id, attempt=ATTEMPT,
                                    columns=list(result.columns), row_count=result.row_count,
                                    truncated=result.truncated, elapsed_ms=result.elapsed_ms))
        try:
            outcomes = RESULT_CHECKS(validated, compiled, result)
        except (ValueError, OSError) as exc:  # the check configuration could not be read
            outcomes = [CheckOutcome("base_checks", "unavailable",
                                     f"The check configuration could not be read ({type(exc).__name__}).",
                                     "unknown")]
        failed = []
        for checked in outcomes:
            audit.append(CheckResultEvent(
                question_id=question_id, attempt=ATTEMPT, check=checked.check,
                passed=checked.outcome in ("passed", "warning"), detail=checked.detail,
                outcome=checked.outcome, config_version=checked.config_version))
            if checked.blocks_release:
                failed.append(checked.check)
        if failed:
            return fail("running", "checks", "Failed result checks: " + ", ".join(failed))

        explanation = explain_plan(validated, compiled)
        text = summarize(validated, compiled, result)
        answered = text.status == "answered"
        self.outcome.answer = Answer(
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
            chosen_meaning=self.chosen_meaning,
        )
        return self.outcome


def run_question(
    question_id: str,
    question: str,
    provider: LLMProvider | Callable[[], LLMProvider],
    *,
    audit: AuditStore | None = None,
    on_stage: Callable[[Stage], None] | None = None,
    today: dt.date | None = None,
) -> Outcome:
    """Run ``question`` once. ``provider`` may be a factory, so a missing key is audited too.

    If the question has more than one meaning, the outcome holds the alternatives in
    ``clarification`` and nothing has run; call :func:`continue_question` with the choice.
    """
    run = _Run(question_id, audit, on_stage, today)

    # --- understanding ------------------------------------------------------------------
    # The ambiguity check (TMP-16). PASS-THROUGH until TMP-20 (capability gate / honest
    # failure) adds its early rejections here.
    run.stage("understanding")
    summary = loader.active_dataset()
    run.audit.append(QuestionEvent(question_id=question_id, question=question,
                                   dataset_fingerprint=summary.fingerprint if summary else None))
    if summary is None:
        return run.fail("understanding", "no_dataset", "No active dataset.")
    try:
        semantic = loader.active_semantic_layer()
    except loader.DatasetError as exc:
        return run.fail("understanding", "semantic_layer", str(exc))
    model = run.provider("understanding", provider)
    if isinstance(model, Outcome):
        return model
    try:
        check = check_ambiguity(question, summary.tables, semantic, model, today=run.today)
    except AmbiguityOutputError as exc:
        return run.fail("understanding", "ambiguity", f"{exc.model} {exc.prompt_version}: {exc}")
    except ProviderError as exc:
        return run.fail("understanding", "provider", f"{exc.kind}: {exc}")
    run.audit.append(ClarificationEvent(
        question_id=question_id, ambiguous=check.ambiguous, model_flagged=check.model_flagged,
        alternatives=[a.for_audit() for a in check.alternatives], rejected=list(check.rejected),
        model=check.model, prompt_version=check.prompt_version))
    if check.ambiguous:
        # Ask, don't guess (H7, P-2): stop here. Nothing has been planned or run.
        run.outcome.clarification = Clarification(check.alternatives, summary.fingerprint)
        return run.outcome

    return run.plan_and_run(question, summary, semantic, model, interpretation=None)


def continue_question(
    question_id: str,
    question: str,
    clarification: Clarification,
    choice: int | None,
    provider: LLMProvider | Callable[[], LLMProvider],
    *,
    audit: AuditStore | None = None,
    on_stage: Callable[[Stage], None] | None = None,
    today: dt.date | None = None,
) -> Outcome:
    """Go on with the meaning the user chose, after revalidating it (RC-20).

    ``choice`` is an alternative's ``id``, or ``None`` for "None of these, rephrase", which
    records the choice and runs nothing. Raises ``ValueError`` for an ``id`` that was not offered.
    """
    alternative = clarification.find(choice) if choice is not None else None
    if choice is not None and alternative is None:
        raise ValueError("That choice was not one of the alternatives offered.")
    run = _Run(question_id, audit, on_stage, today)
    run.stage("understanding")
    if alternative is None:
        run.audit.append(ClarificationChoiceEvent(question_id=question_id, choice=None))
        return run.fail("understanding", "rephrase", None)

    # Revalidate against what is active now, not what was active when the choices were made.
    interpretation = alternative.interpretation
    summary, semantic, issues = loader.active_dataset(), None, []
    if summary is None or summary.fingerprint != clarification.dataset_fingerprint:
        issues = [{"field": "(dataset)", "code": "dataset_changed",
                   "problem": "the loaded dataset is not the one the choices were checked against"}]
    else:
        try:
            semantic = loader.active_semantic_layer()
        except loader.DatasetError as exc:
            issues = [{"field": "(semantic layer)", "code": "semantic_layer", "problem": str(exc)}]
        else:
            issues = revalidate(interpretation, summary.tables, semantic, today=run.today)
    run.audit.append(ClarificationChoiceEvent(
        question_id=question_id, choice=alternative.id,
        interpretation=interpretation.model_dump(mode="json"), valid=not issues, issues=issues))
    if issues:
        return run.fail("understanding", "choice_invalid",
                        "The chosen meaning failed revalidation: "
                        + "; ".join(f"{i['field']}: {i['problem']}" for i in issues))

    model = run.provider("planning", provider)
    if isinstance(model, Outcome):
        return model
    text = alternative.text
    run.chosen_meaning = {"measure": text.measure, "grouping": text.grouping, "time_period": text.time_period}
    return run.plan_and_run(question, summary, semantic, model,
                            interpretation=interpretation.model_dump(mode="json"))
