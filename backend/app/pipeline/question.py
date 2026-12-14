"""One question: clarify -> (plan -> validate -> compile -> execute -> check) x <=3 -> summary.

TMP-14 (Issue #23), TMP-16 (Issue #26), TMP-19 (Issue #10) and TMP-20 (Issue #29). RC-03,
RC-04, RC-06, RC-09, RC-11, RC-12, RC-20, RC-22, US-03, US-04, US-06, US-07; H1, H3, H4, H5, H6,
H7, H10; AR-2, AR-3, AR-5, AR-7, AR-12.

This is the only path from the API to the pipeline. It reports its current stage through
``on_stage`` (understanding, planning, checking, running), and writes an audit event for
every step, including failures (H10):

- ``question`` with the dataset fingerprint;
- ``clarification`` with the ambiguity check's outcome: the schema-valid alternatives shown,
  and the issues of any dropped (TMP-16);
- ``clarification_choice`` with the user's choice and its revalidation;
- ``plan_attempt`` with the drafted plan (or ``None``), the model identifier and the prompt
  version, so every plan is stored and results can be reproduced (RC-06);
- ``risk_classification`` with the validated plan's RC-18 risk class, the rules behind it, its
  registry checks and the policy versions (TMP-22); every corrected plan is classified again;
- ``compiled_query`` with the SQL, the resolved plan and the dates it used;
- ``execution`` with the result's metadata (never row values);
- ``check_result`` for each result check, run under the *running* stage;
- ``error`` with the stage and message whenever a step fails;
- (v8, #37) ``capability`` with the validator's result, ``attempt_outcome`` with how each attempt
  ended (for the replay), ``answer`` with the released answer as shown (the only event with
  result values; local only, never sent to the model), and ``outcome`` with how the question
  ended. The ``question`` event also records the semantic-layer and plan-schema versions.

**Early rejection (RC-20, US-07, POLICY P-4, D-5; TMP-20).** First in the understanding
stage, before the model is called, fixed rules (:mod:`app.pipeline.rejection`) refuse data
changes, forecasts, causal "why" questions and other unsupported requests. Nothing is planned,
compiled or run, and the rejection is audited. A question about data the dataset does not
have is refused as ``missing_data`` when the validator rejects every attempt's plan only for
naming tables, columns, terms or metrics that do not exist: before anything is compiled.
Each rejection, and every failure about the question, carries a templated, schema-valid
rephrasing. A failed model call (unavailable, timed out, rate-limited, not configured) ends
the run at once with a clear service error and nothing partial (RC-12).

**Clarification (H7, RC-20, P-2).** The understanding stage asks the ambiguity check
(:mod:`app.pipeline.ambiguity`) whether the question has more than one meaning. If it does,
:func:`run_question` stops with :attr:`Outcome.clarification` set and *nothing has run*: no
plan, no query. :func:`continue_question` takes the user's choice, revalidates it against the
dataset and semantic layer active then, records it, and only then plans with that meaning.
"None of these, rephrase" (no choice) runs nothing.

**Bounded self-correction (H6, RC-04, DD-05; TMP-19).** A run makes at most
:data:`MAX_ATTEMPTS` (3) planning attempts. Only three concrete signals start another attempt,
and the next prompt carries that specific error (``previous_error``):

- the drafted plan is not a valid plan (IR schema issues) or the validator rejects it;
- the database refuses or stops the query (a :class:`QueryError`, timeouts included); the
  error goes to the model with its literal values removed (H4, POLICY D-1), and the full error
  stays in the local audit log;
- a result check ``failed`` (TMP-18, TMP-23a).

Nothing else retries: not an empty result (a warning, POLICY P-8), not an ``unavailable``
check, not a provider failure, and not a compile error (deterministic code refusing a checked
plan).

**Mandatory checks (RC-18, US-11; TMP-22, TMP-23a, TMP-23b).** The base checks run for every
plan; the Medium- and High-risk checks run when the risk classifier makes them mandatory. A
mandatory, built check that comes back ``unavailable``, or gives no outcome, stops the run with
honest failure (``checks_unavailable``), no retry and no number (owner decision 5A on #32).
That block, and incomplete provenance (``provenance_incomplete``, #35), now go through the trust
policy (TMP-24, #34): every attempt that reaches the release decision records its verification
support, and Not available blocks the answer. The model is never asked to judge its own answer. Every attempt writes its own
``plan_attempt``, ``compiled_query``, ``execution``, ``check_result`` and ``error`` events under
its attempt number, and every corrected plan goes through the validator again. A failed
attempt's result is never shown: an answer is built only from the attempt that passed. After
the third failure the run fails with the last reason, the attempts made, and no number (H5).
``on_attempt`` reports the current attempt number, for "Attempt n of 3".

Nothing waits for the user between validation and execution. ``on_preview`` gets the capability
and risk preview (:mod:`app.pipeline.preview`, #36) after the plan is checked and before the
answer query runs.
"""

from __future__ import annotations

import datetime as dt
import decimal
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from app.audit.events import (
    AnswerEvent,
    AttemptOutcomeEvent,
    AuditStore,
    CapabilityEvent,
    CheckResultEvent,
    ClarificationChoiceEvent,
    ClarificationEvent,
    CompiledQueryEvent,
    ErrorEvent,
    ExecutionEvent,
    OutcomeEvent,
    PlanAttemptEvent,
    ProvenanceEvent,
    QuestionEvent,
    RiskClassificationEvent,
    TrustAssessmentEvent,
)
from app.pipeline import loader
from app.pipeline.ambiguity import Alternative, AmbiguityOutputError, check_ambiguity, revalidate
from app.pipeline.checks import (
    HIGH_CHECKS,
    MEDIUM_CHECKS,
    CheckOutcome,
    load_config,
    load_high_config,
    load_medium_config,
    run_base_checks,
    run_high_checks,
    run_medium_checks,
)
from app.pipeline.checks.base import BASE_CHECKS
from app.pipeline.compiler import CompileError, CompiledQuery, compile_plan
from app.pipeline.executor import NoActiveDatasetError, QueryError, QueryResult, run_select
from app.pipeline.explain import explain_plan, summarize
from app.pipeline.ir import IR_VERSION, PlanSchemaError
from app.pipeline.planner import LLMProvider, PlannerOutputError, ProviderError, default_provider, plan_query
from app.pipeline.rejection import MISSING_DATA_CODES, reject_early, suggest
from app.pipeline.followups import build_follow_ups
from app.pipeline.preview import Preview, build_preview
from app.pipeline.provenance import build_provenance
from app.pipeline.provenance import unbuildable as unbuildable_provenance
from app.pipeline.risk import classify
from app.pipeline.trust import STAGE_CHECKS, CheckSignal, TrustSignals
from app.pipeline.trust import assess as assess_trust
from app.pipeline.sql_gate import UnsafeSQLError
from app.pipeline.validator import PlanValidationError, ValidatedPlan, validate_plan
from app.semantic.schema import FORMAT_VERSION as SEMANTIC_FORMAT_VERSION

Stage = Literal["understanding", "planning", "checking", "running"]
STAGES: tuple[Stage, ...] = ("understanding", "planning", "checking", "running")

__all__ = ["Answer", "AttemptRecord", "Clarification", "Failure", "MAX_ATTEMPTS", "Outcome", "ProviderFactory",
           "REASONS", "RESULT_CHECKS", "STAGES", "Stage", "continue_question", "default_provider",
           "run_question"]

ProviderFactory = Callable[[], LLMProvider]

#: At most three planning attempts per question (H6, RC-04). Never a fourth.
MAX_ATTEMPTS = 3

# Fixed, plain-English failure reasons. They hold no values from the data or the error, so a
# failed response never carries a number (H5). The full error is in the audit log.
REASONS = {
    "no_dataset": "No dataset is loaded. Load the sample dataset or upload a CSV, then ask again.",
    "semantic_layer": "The business terms for this dataset could not be read, so nothing was run.",
    "provider": "The AI planning service did not answer, so nothing was run on your data.",
    "service_unavailable": "The AI planning service is not available right now, so nothing was run on "
                           "your data. Try again in a moment.",
    "service_rate_limited": "The AI planning service is busy and refused more requests for now, so "
                            "nothing was run on your data. Wait a minute, then try again.",
    "service_not_configured": "The AI planning service is not set up on this computer (its API key or "
                              "model name is missing), so nothing was run.",
    "data_change": "Querious only reads your data and never changes it, so nothing was run.",
    "forecast": "Querious answers questions about data that already exists. It does not forecast "
                "or predict future values, so nothing was run.",
    "causal": "Querious can show what your data contains, but not why it happened, so nothing was run.",
    "unsupported": "This is not something Querious can do with your data, so nothing was run.",
    "unsupported_aggregate": "Querious can't compute medians, percentiles, modes, standard deviations or "
                             "variances yet. It can compute totals, averages, minimums, maximums and "
                             "counts, so nothing was run.",
    "missing_data": "Your dataset does not have the data this question asks about, so nothing was "
                    "run on your data.",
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
    "checks_unavailable": "A required check could not run, so there is no answer to show.",
    "provenance_incomplete": "Querious could not record which data the answer used, so there is no "
                             "answer to show.",
}

#: The same reasons, worded for a run in which at least one attempt ran a query, so they never
#: claim that nothing was run (Issue #30, from the #29 review). The failure screen also says
#: how many attempts ran a query.
REASONS_AFTER_RUN = {
    "provider": "The AI planning service stopped answering, so there is no answer to show.",
    "service_unavailable": "The AI planning service stopped answering, so there is no answer to show. "
                           "Try again in a moment.",
    "service_rate_limited": "The AI planning service is busy and refused more requests for now, so there "
                            "is no answer to show. Wait a minute, then try again.",
    "service_not_configured": "The AI planning service is no longer set up on this computer, so there is "
                              "no answer to show.",
    "plan_invalid": "Querious could not turn your question into a plan it can check, so there is no "
                    "answer to show.",
    "plan_rejected": "The plan for your question did not pass the checks, so there is no answer to show.",
    "compile": "The checked plan could not be turned into a safe query, so there is no answer to show.",
}


@dataclass(frozen=True)
class AttemptRecord:
    """How one planning attempt ended, for the failure screen's attempt list (Issue #30).

    ``reason`` is a fixed reason code (or ``answered``); ``ran_query`` says whether the attempt
    reached the database. No values from the data (H5).
    """

    attempt: int
    stage: Stage
    reason: str
    ran_query: bool


#: Failures about the question itself: these come with a rephrasing suggestion.
REPHRASED = frozenset({"data_change", "forecast", "causal", "unsupported", "unsupported_aggregate", "missing_data",
                       "plan_invalid", "plan_rejected", "compile", "query", "checks"})

#: How each kind of failed model call is reported (RC-12).
SERVICE_REASONS = {"unavailable": "service_unavailable", "timeout": "service_unavailable",
                   "rate_limited": "service_rate_limited", "not_configured": "service_not_configured"}


def _service_reason(exc: ProviderError) -> str:
    return SERVICE_REASONS.get(exc.kind, "provider")


#: The result checks, run under the running stage: the base checks (TMP-18, Issue #28). Each
#: returns one outcome. ``failed`` is a correction signal (TMP-19); a mandatory check that is
#: ``unavailable``, or gives no outcome at all, stops the run without a retry (#32, 5A).
ResultChecks = Callable[[ValidatedPlan, CompiledQuery, QueryResult], list[CheckOutcome]]
RESULT_CHECKS: ResultChecks = run_base_checks

#: The Medium-risk checks (TMP-23a, Issue #32), run only when mandatory for the plan.
MediumChecks = Callable[[ValidatedPlan, CompiledQuery, QueryResult, Any, list[str]], list[CheckOutcome]]
MEDIUM_RESULT_CHECKS: MediumChecks = run_medium_checks

#: The provenance builder (TMP-25, Issue #35), run for the attempt whose answer is released.
PROVENANCE_BUILDER = build_provenance

#: The trust policy (TMP-24, Issue #34): recorded signals in, verification support out.
TRUST_POLICY = assess_trust

#: The High-risk checks (TMP-23b, Issue #33), run only when mandatory for the plan. They also get
#: the meaning the user chose on the Clarify screen, if any.
HighChecks = Callable[[ValidatedPlan, CompiledQuery, QueryResult, Any, list[str], Any], list[CheckOutcome]]
HIGH_RESULT_CHECKS: HighChecks = run_high_checks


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
    # The business terms the plan used, with their definitions from semantic_layer.yaml (H8), for
    # "How I got this" (TMP-27, Issue #6). Names and fixed text only.
    terms: tuple[dict[str, str], ...] = ()
    # Up to three schema-validated follow-up questions (TMP-32, Issue #41): templated from the final
    # checked plan, no model call (RC-21). Each is asked as a new question when picked.
    follow_ups: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class Failure:
    """Why the run stopped and what was tried. No number (H5)."""

    reason: str
    message: str
    stage: Stage
    tried: tuple[Stage, ...]
    attempts: int = 0  # planning attempts made (0 if it stopped before planning)
    # A templated, schema-valid way to ask instead (TMP-20); names only, no data values (H5).
    rephrasing: str | None = None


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
    attempts: int = 0  # planning attempts made
    attempt_log: list[AttemptRecord] = field(default_factory=list)  # how each attempt ended

    @property
    def queries_run(self) -> int:
        """How many attempts ran a query on the data (reached the running stage)."""
        return sum(1 for record in self.attempt_log if record.ran_query)


@dataclass(frozen=True)
class _Retry:
    """An attempt failed on a concrete signal (H6). ``feedback`` goes to the next prompt."""

    stage: Stage
    reason: str
    feedback: PlanValidationError | PlanSchemaError | str


class _Run:
    """The shared steps of one run: stage reporting, failures and the plan-to-answer path."""

    def __init__(self, question_id: str, audit: AuditStore | None,
                 on_stage: Callable[[Stage], None] | None, today: dt.date | None,
                 on_attempt: Callable[[int], None] | None = None,
                 on_preview: Callable[[Preview], None] | None = None):
        self.question_id = question_id
        self.on_preview = on_preview
        self.audit = audit or AuditStore()
        self.on_stage = on_stage
        self.on_attempt = on_attempt
        self.today = today or dt.date.today()
        self.outcome = Outcome(question_id)
        self.chosen_meaning: dict[str, str | None] | None = None
        self.attempt = 1  # the attempt events are written under
        self.tables: list[Any] = []  # the active dataset's tables, for rephrasing suggestions
        self._ran_query = False  # whether the current attempt's query reached the database

    def stage(self, name: Stage) -> None:
        self.outcome.stages.append(name)
        if self.on_stage is not None:
            self.on_stage(name)

    def fail(self, name: Stage, reason: str, error: str | None) -> Outcome:
        """Stop with ``reason``. ``error`` is audited; ``None`` means nothing went wrong to record."""
        self.record_error(name, reason, error)
        suggestion = suggest(reason, self.tables) if reason in REPHRASED else None
        message = REASONS[reason]
        if self.outcome.queries_run and reason in REASONS_AFTER_RUN:
            message = REASONS_AFTER_RUN[reason]  # never "nothing was run" after a query ran
        self.outcome.failure = Failure(reason, message, name, tuple(self.outcome.stages),
                                       self.outcome.attempts, suggestion.text if suggestion else None)
        return self.outcome

    def record_error(self, name: Stage, reason: str, error: str | None) -> None:
        """Audit the full error under the current attempt (H10). It stays local (POLICY D-1)."""
        if error is not None:
            self.audit.append(ErrorEvent(question_id=self.question_id, attempt=self.attempt, stage=name,
                                         message=error or reason))

    def provider(self, name: Stage, provider: LLMProvider | Callable[[], LLMProvider]) -> LLMProvider | Outcome:
        try:
            return provider if isinstance(provider, LLMProvider) else provider()
        except ProviderError as exc:
            return self.fail(name, _service_reason(exc), f"{exc.kind}: {exc}")

    def plan_and_run(self, question: str, summary: Any, semantic: Any, model: LLMProvider,
                     interpretation: dict[str, Any] | None) -> Outcome:
        """Plan, check and run, correcting on concrete signals, at most ``MAX_ATTEMPTS`` times."""
        feedback: PlanValidationError | PlanSchemaError | str | None = None
        failed: list[_Retry] = []
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self.attempt = self.outcome.attempts = attempt
            if self.on_attempt is not None:
                self.on_attempt(attempt)
            result = self._attempt(question, summary, semantic, model, interpretation, feedback)
            if isinstance(result, Outcome):
                ended = result.failure
                self._log_attempt(AttemptRecord(
                    attempt, ended.stage if ended else "running", ended.reason if ended else "answered",
                    ran_query=ended is None or self._ran_query))
                return result
            self._log_attempt(AttemptRecord(attempt, result.stage, result.reason,
                                            ran_query=result.stage == "running"))
            failed.append(result)
            if attempt == MAX_ATTEMPTS:  # the third failure: honest failure, no number (H5, H6)
                if _missing_data(failed):
                    # Audit the classification itself, under the last attempt (H10).
                    return self.fail(result.stage, "missing_data",
                                     "Missing data: every attempt's plan was refused only for naming "
                                     "tables, columns, terms or metrics the dataset does not have.")
                return self.fail(result.stage, result.reason, None)
            feedback = result.feedback
        raise AssertionError("unreachable")  # pragma: no cover

    def _log_attempt(self, record: AttemptRecord) -> None:
        """Keep how the attempt ended, and audit it for the correction replay (RC-22, #37)."""
        self.outcome.attempt_log.append(record)
        label = ("answer_released" if record.reason == "answered"
                 else "executed_failed_checks" if record.ran_query else "not_executed")
        self.audit.append(AttemptOutcomeEvent(question_id=self.question_id, attempt=record.attempt,
                                              stage=record.stage, reason=record.reason,
                                              ran_query=record.ran_query, label=label))

    def _signal(self, name: Stage, reason: str, error: str,
                feedback: PlanValidationError | PlanSchemaError | str) -> _Retry:
        """An attempt failed on a concrete signal: audit the full error and ask for a retry."""
        self.record_error(name, reason, error)
        return _Retry(name, reason, feedback)

    def _attempt(self, question: str, summary: Any, semantic: Any, model: LLMProvider,
                 interpretation: dict[str, Any] | None,
                 feedback: PlanValidationError | PlanSchemaError | str | None) -> Outcome | _Retry:
        question_id, audit, fail, attempt = self.question_id, self.audit, self.fail, self.attempt
        self._ran_query = False  # set once this attempt's query has reached the database

        # --- planning -------------------------------------------------------------------
        self.stage("planning")
        try:
            drafted = plan_query(question, summary.tables, semantic, model,
                                 previous_error=feedback, interpretation=interpretation)
        except PlannerOutputError as exc:
            audit.append(PlanAttemptEvent(question_id=question_id, attempt=attempt, plan=None,
                                          model=exc.model, prompt_version=exc.prompt_version))
            return self._signal("planning", "plan_invalid", str(exc), exc)
        except ProviderError as exc:
            audit.append(PlanAttemptEvent(question_id=question_id, attempt=attempt, plan=None,
                                          model=model.model_name))
            return fail("planning", _service_reason(exc), f"{exc.kind}: {exc}")
        audit.append(PlanAttemptEvent(question_id=question_id, attempt=attempt,
                                      plan=drafted.plan.model_dump(mode="json"),
                                      model=drafted.model, prompt_version=drafted.prompt_version))

        # --- checking: every plan, corrected or not, is validated again ---------------------
        self.stage("checking")
        try:
            validated: ValidatedPlan = validate_plan(drafted.plan, summary.tables, semantic)
        except PlanValidationError as exc:
            audit.append(CapabilityEvent(question_id=question_id, attempt=attempt, supported=False,
                                         issues=[issue.model_dump(mode="json") for issue in exc.issues]))
            return self._signal("checking", "plan_rejected", str(exc), exc)
        audit.append(CapabilityEvent(question_id=question_id, attempt=attempt, supported=True))
        # The RC-18 risk class, by fixed rules (no model). A question whose meaning the user chose
        # on the Clarify screen required semantic clarification, so it is High.
        risk = classify(validated, clarified=interpretation is not None, tables=summary.tables)
        audit.append(RiskClassificationEvent(question_id=question_id, attempt=attempt, **risk.for_audit()))
        try:
            compiled = compile_plan(validated, semantic, today=self.today)
        except (CompileError, UnsafeSQLError) as exc:
            return fail("checking", "compile", str(exc))
        audit.append(CompiledQueryEvent(
            question_id=question_id, attempt=attempt, sql=compiled.sql,
            plan=compiled.plan.model_dump(mode="json"), today=compiled.today.isoformat(),
            resolved_dates=[{"source": d.source, "last": d.last, "unit": d.unit,
                             "start": d.start.isoformat(), "end": d.end.isoformat()}
                            for d in compiled.resolved_dates],
            semantic_version=compiled.semantic_version,
        ))
        # The capability and risk preview (RC-20, #36): sent once the plan is checked, before the
        # answer query runs. Nothing waits for the user. A corrected plan sends a new preview.
        if self.on_preview is not None:
            self.on_preview(build_preview(validated, risk, attempt))

        # --- running (no confirmation step before this) --------------------------------------
        self.stage("running")
        try:
            self._ran_query = True
            result = run_select(compiled.sql)
        except QueryError as exc:
            # The full error is audited; the model gets it with literal values removed (H4).
            return self._signal("running", "query", str(exc), str(exc))
        except (UnsafeSQLError, NoActiveDatasetError) as exc:
            self._ran_query = False  # refused before reaching the data
            return fail("running", "query", str(exc))
        audit.append(ExecutionEvent(question_id=question_id, attempt=attempt,
                                    columns=list(result.columns), row_count=result.row_count,
                                    truncated=result.truncated, elapsed_ms=result.elapsed_ms))
        # The configurations were validated at startup (app.main); each check's own errors are
        # recorded as that check's outcome. The Medium- and High-risk checks run only when mandatory.
        required = {c.check for c in risk.checks if c.mandatory and c.implemented}
        outcomes = list(RESULT_CHECKS(validated, compiled, result))
        medium = [name for name in MEDIUM_CHECKS if name in required]
        if medium:
            outcomes += MEDIUM_RESULT_CHECKS(validated, compiled, result, summary.tables, medium)
        high = [name for name in HIGH_CHECKS if name in required]
        if high:
            outcomes += HIGH_RESULT_CHECKS(validated, compiled, result, summary.tables, high, interpretation)
        # A mandatory result check that gave no outcome (it is turned off in its configuration)
        # is recorded as unavailable, so it cannot be skipped silently (#32 review, 5A).
        produced = {c.check for c in outcomes}
        for name in [*BASE_CHECKS, *MEDIUM_CHECKS, *HIGH_CHECKS]:
            if name in required and name not in produced:
                version = (load_medium_config() if name in MEDIUM_CHECKS
                           else load_high_config() if name in HIGH_CHECKS else load_config()).version
                outcomes.append(CheckOutcome(name, "unavailable",
                                             "The check is turned off in the configuration.", version))
        failed = []
        for checked in outcomes:
            audit.append(CheckResultEvent(
                question_id=question_id, attempt=attempt, check=checked.check,
                passed=checked.outcome in ("passed", "warning"), detail=checked.detail,
                outcome=checked.outcome, config_version=checked.config_version))
            if checked.blocks_release:
                failed.append(checked)
        if failed:
            # Only a "failed" outcome is a signal; warnings (an empty result) and unavailable
            # checks are not (POLICY P-8). Details hold names and limits only, never row values.
            message = "Failed result checks: " + "; ".join(
                f"{c.check}: {c.detail}" if c.detail else c.check for c in failed)
            return self._signal("running", "checks", message, message)
        # Provenance (RC-19, #35): which data the answer used, from the plan and execution metadata.
        try:
            provenance = PROVENANCE_BUILDER(validated, compiled, result, summary)
        except Exception as exc:  # noqa: BLE001 - recorded as incomplete provenance, never dropped
            provenance = unbuildable_provenance(result, summary, type(exc).__name__)
        audit.append(ProvenanceEvent(question_id=question_id, attempt=attempt, **provenance.for_audit()))

        # Verification support (RC-17, #34): from the recorded signals only. Not available blocks
        # the answer: honest failure, no retry, no number (#32 5A; #35).
        produced = {c.check: c for c in outcomes}
        signals = TrustSignals(
            interpretation="chosen" if interpretation is not None else "clear",
            validated=True, compiled=True, executed=True, attempt=attempt,
            checks=tuple(
                [CheckSignal(c.check, "passed", c.mandatory) for c in risk.checks if c.check in STAGE_CHECKS]
                # A mandatory check that is not built yet is logged as not run and does not block
                # (owner decision on #31 and 5A on #32): it counts as mandatory only when built.
                + [CheckSignal(c.check, produced[c.check].outcome if c.check in produced else "not_run",
                               c.check in required, produced[c.check].detail if c.check in produced else None)
                   for c in risk.checks if c.check not in STAGE_CHECKS and (c.mandatory or c.check in produced)]
                + [CheckSignal(o.check, o.outcome, False, o.detail) for o in outcomes
                   if o.check not in {c.check for c in risk.checks}]),
            truncated=result.truncated,
            provenance_complete=provenance.complete,
            provenance_missing=tuple(provenance.missing))
        trust = TRUST_POLICY(signals)
        audit.append(TrustAssessmentEvent(
            question_id=question_id, attempt=attempt, level=trust.level, reasons=list(trust.reasons),
            blocked_by=list(trust.blocked_by), signals=signals.for_audit(), policy_version=trust.policy_version))
        if not trust.released:
            if "unavailable_checks" in trust.blocked_by:
                # Named from the signals that blocked it, so a check that gave no outcome is named too.
                missing = [c for c in signals.checks if c.mandatory and c.outcome in ("unavailable", "not_run")]
                return fail("running", "checks_unavailable", "Mandatory checks could not run: " + "; ".join(
                    f"{c.check}: {c.detail}" if c.detail else f"{c.check}: not run" for c in missing))
            if "provenance" in trust.blocked_by:
                return fail("running", "provenance_incomplete",
                            "Provenance is incomplete: " + ", ".join(provenance.missing) + ".")
            return fail("running", "checks", "Verification support is not available: "
                        + ", ".join(trust.blocked_by) + ".")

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
            terms=tuple({"name": t.name, "description": t.description} for t in validated.terms.values()),
            columns=result.columns,
            rows=result.rows if answered else [],
            row_count=result.row_count if answered else 0,
            truncated=result.truncated,
            chosen_meaning=self.chosen_meaning,
            follow_ups=tuple(f.for_api() for f in build_follow_ups(validated, summary.tables, semantic, question)),
        )
        answer = self.outcome.answer
        # The result summary (RC-09, #37): the answer exactly as shown, so reopening it never
        # reruns the query (P-7). Local only; never sent to the model (H4, D-1).
        audit.append(AnswerEvent(
            question_id=question_id, attempt=attempt, status=answer.status, headline=answer.headline,
            summary=answer.summary, message=answer.message, how_i_read=list(answer.how_i_read),
            plan_steps=list(answer.plan_steps), terms=list(answer.terms), chosen_meaning=answer.chosen_meaning,
            follow_ups=list(answer.follow_ups),
            columns=list(answer.columns), rows=[[_json_value(v) for v in row] for row in answer.rows],
            row_count=answer.row_count, truncated=answer.truncated))
        return self.outcome


def _json_value(value: Any) -> Any:
    """A result value as JSON, the way the API sends it (decimals as numbers, dates as ISO text)."""
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (dt.date, dt.datetime, dt.time)):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _record_outcome(audit: AuditStore, outcome: Outcome) -> Outcome:
    """Audit how the question ended, for history (RC-09, US-08; #37). Fixed text only (H5)."""
    failure, answer = outcome.failure, outcome.answer
    state = ("failed" if failure is not None else "clarify" if outcome.clarification is not None
             else answer.status if answer is not None else "failed")
    audit.append(OutcomeEvent(
        question_id=outcome.question_id, state=state,
        reason=failure.reason if failure else None, stage=failure.stage if failure else None,
        message=failure.message if failure else None, rephrasing=failure.rephrasing if failure else None,
        tried=list(failure.tried) if failure else [], attempts=outcome.attempts,
        queries_run=outcome.queries_run))
    return outcome


def _missing_data(failed: list[_Retry]) -> bool:
    """Every attempt was refused by the validator only for names the dataset does not have (US-07).

    Then nothing was compiled or run. One attempt that failed any other way (it ran, or its
    plan was malformed) means the run is not called missing data.
    """
    return bool(failed) and all(
        retry.reason == "plan_rejected" and isinstance(retry.feedback, PlanValidationError)
        and retry.feedback.issues and all(i.code in MISSING_DATA_CODES for i in retry.feedback.issues)
        for retry in failed)


def run_question(
    question_id: str,
    question: str,
    provider: LLMProvider | Callable[[], LLMProvider],
    *,
    audit: AuditStore | None = None,
    on_stage: Callable[[Stage], None] | None = None,
    today: dt.date | None = None,
    on_attempt: Callable[[int], None] | None = None,
    on_preview: Callable[[Preview], None] | None = None,
) -> Outcome:
    """Run ``question``. ``provider`` may be a factory, so a missing key is audited too.

    If the question has more than one meaning, the outcome holds the alternatives in
    ``clarification`` and nothing has run; call :func:`continue_question` with the choice.
    """
    audit = audit or AuditStore()
    return _record_outcome(audit, _run_question(question_id, question, provider, audit=audit,
                                                on_stage=on_stage, today=today, on_attempt=on_attempt,
                                                on_preview=on_preview))


def _run_question(question_id: str, question: str, provider: LLMProvider | Callable[[], LLMProvider], *,
                  audit: AuditStore, on_stage: Callable[[Stage], None] | None, today: dt.date | None,
                  on_attempt: Callable[[int], None] | None,
                  on_preview: Callable[[Preview], None] | None = None) -> Outcome:
    run = _Run(question_id, audit, on_stage, today, on_attempt, on_preview)

    # --- understanding ------------------------------------------------------------------
    # The ambiguity check (TMP-16). PASS-THROUGH until TMP-20 (capability gate / honest
    # failure) adds its early rejections here.
    run.stage("understanding")
    summary = loader.active_dataset()
    semantic, semantic_error = None, None
    if summary is not None:  # read first, so the question is recorded with its versions (#37)
        try:
            semantic = loader.active_semantic_layer()
        except loader.DatasetError as exc:
            semantic_error = exc
    run.audit.append(QuestionEvent(
        question_id=question_id, question=question,
        dataset_fingerprint=summary.fingerprint if summary else None,
        semantic_version=semantic.version if semantic else None,
        semantic_format_version=SEMANTIC_FORMAT_VERSION if semantic else None, ir_version=IR_VERSION))
    if summary is None:
        return run.fail("understanding", "no_dataset", "No active dataset.")
    run.tables = summary.tables
    if semantic_error is not None:
        return run.fail("understanding", "semantic_layer", str(semantic_error))
    # Early rejection by fixed rules, before the model is called (RC-20, P-4, D-5; H1).
    rejection = reject_early(question)
    if rejection is not None:
        return run.fail("understanding", rejection.kind,
                        f"Early rejection: {rejection.kind} (rule {rejection.rule}).")
    model = run.provider("understanding", provider)
    if isinstance(model, Outcome):
        return model
    try:
        check = check_ambiguity(question, summary.tables, semantic, model, today=run.today)
    except AmbiguityOutputError as exc:
        return run.fail("understanding", "ambiguity", f"{exc.model} {exc.prompt_version}: {exc}")
    except ProviderError as exc:
        return run.fail("understanding", _service_reason(exc), f"{exc.kind}: {exc}")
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
    on_attempt: Callable[[int], None] | None = None,
    on_preview: Callable[[Preview], None] | None = None,
) -> Outcome:
    """Go on with the meaning the user chose, after revalidating it (RC-20).

    ``choice`` is an alternative's ``id``, or ``None`` for "None of these, rephrase", which
    records the choice and runs nothing. Raises ``ValueError`` for an ``id`` that was not offered.
    """
    alternative = clarification.find(choice) if choice is not None else None
    if choice is not None and alternative is None:
        raise ValueError("That choice was not one of the alternatives offered.")
    audit = audit or AuditStore()
    return _record_outcome(audit, _continue_question(question_id, question, clarification, alternative,
                                                     provider, audit=audit, on_stage=on_stage, today=today,
                                                     on_attempt=on_attempt, on_preview=on_preview))


def _continue_question(question_id: str, question: str, clarification: Clarification,
                       alternative: Alternative | None, provider: LLMProvider | Callable[[], LLMProvider], *,
                       audit: AuditStore, on_stage: Callable[[Stage], None] | None, today: dt.date | None,
                       on_attempt: Callable[[int], None] | None,
                       on_preview: Callable[[Preview], None] | None = None) -> Outcome:
    run = _Run(question_id, audit, on_stage, today, on_attempt, on_preview)
    run.stage("understanding")
    if alternative is None:
        run.audit.append(ClarificationChoiceEvent(question_id=question_id, choice=None))
        return run.fail("understanding", "rephrase", None)

    # Revalidate against what is active now, not what was active when the choices were made.
    interpretation = alternative.interpretation
    summary, semantic, issues = loader.active_dataset(), None, []
    run.tables = summary.tables if summary is not None else []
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
