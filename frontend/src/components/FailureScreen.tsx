import type { AttemptRecord, QuestionStatus } from "../api";
import { NotAvailableCard } from "./EvidenceCards";

type Failed = Extract<QuestionStatus, { state: "failed" }>;

interface Props {
  question: string;
  status: Failed;
  /** Back to Ask with the question kept, to reword it. */
  onRephrase: () => void;
  /** Ask the same question again (the service-unavailable state). */
  onTryAgain: () => void;
  /** Ask a suggested question. */
  onAsk: (question: string) => void;
  /** Open the data overview. */
  onSeeData: () => void;
}

/** Failures of the AI service: the state with Try again (RC-12). */
const SERVICE = new Set(["service_unavailable", "service_rate_limited", "service_not_configured", "provider"]);

const TITLES: Record<string, string> = {
  data_change: "Querious can’t change your data",
  service_unavailable: "The AI service isn’t responding",
  provider: "The AI service isn’t responding",
  service_rate_limited: "The AI service is busy",
  service_not_configured: "The AI service isn’t set up",
};
const DEFAULT_TITLE = "I can’t answer this reliably";

// The capability line: what kind of request this was, in fixed words (H9).
const CAPABILITY: Record<string, string> = {
  data_change: "Changing or deleting data: not supported (Querious is read-only).",
  forecast: "Forecasting future values: not supported.",
  causal: "Explaining why something happened: not supported.",
  unsupported: "This kind of request: not supported.",
  unsupported_aggregate:
    "Medians, percentiles, modes and spreads: not supported yet (totals, averages, minimums, maximums and counts are).",
  missing_data: "Supported operation, but the data it needs is missing.",
  plan_invalid: "Could not match the question to supported operations on this data.",
  plan_rejected: "Could not match the question to supported operations on this data.",
  compile: "Supported operation, but the plan could not be turned into a safe query.",
  query: "Supported operation, but the query did not finish on your data.",
  checks: "Supported operation, but the result did not pass its checks.",
  checks_unavailable: "Supported operation, but a required check of the result could not run.",
  provenance_incomplete: "Supported operation, but the data the answer used could not be recorded.",
};
const SERVICE_CAPABILITY = "Not reached: the AI service did not answer.";
const DEFAULT_CAPABILITY = "Not reached.";
// When an earlier attempt already ran a query, these replace the lines above that would
// wrongly say the check was never reached or the question never matched.
const SERVICE_AFTER_A_QUERY =
  "Supported operation: an earlier attempt ran a query, then the AI service stopped answering.";
const PLAN_AFTER_A_QUERY =
  "Supported operation: an earlier attempt ran a query, but no later plan passed its checks.";
const PLAN_REASONS = new Set(["plan_invalid", "plan_rejected", "compile"]);

/** How many attempts ran a query on the data. */
function queriesRun(status: Failed): number {
  return status.queries_run ?? (status.attempts ?? []).filter((a) => a.ran_query).length;
}

/** The capability line, which never contradicts the attempt list. */
export function capabilityLine(status: Failed): string {
  const reason = status.failure.reason;
  const ran = queriesRun(status) > 0;
  if (SERVICE.has(reason)) return ran ? SERVICE_AFTER_A_QUERY : SERVICE_CAPABILITY;
  if (ran && PLAN_REASONS.has(reason)) return PLAN_AFTER_A_QUERY;
  return CAPABILITY[reason] ?? DEFAULT_CAPABILITY;
}

// How each attempt ended, in words.
const ATTEMPT_REASON: Record<string, string> = {
  plan_invalid: "The drafted plan was not a valid plan.",
  plan_rejected: "The plan did not pass validation.",
  compile: "The checked plan could not be turned into a safe query.",
  query: "The query did not finish on your data.",
  checks: "The query ran, but its result did not pass the checks.",
  checks_unavailable: "The query ran, but a required check of its result could not run.",
  provenance_incomplete: "The query ran, but the data it used could not be recorded.",
  provider: "The AI service did not answer.",
  service_unavailable: "The AI service did not answer.",
  service_rate_limited: "The AI service refused more requests for now.",
  service_not_configured: "The AI service is not set up.",
};

/** The attempt's outcome label: status in words, never by colour alone (E-2). */
export function attemptOutcome(record: AttemptRecord): string {
  if (!record.ran_query) return "Not executed";
  if (record.reason === "checks") return "Ran a query, failed its checks";
  if (record.reason === "checks_unavailable") return "Ran a query, a required check could not run";
  if (record.reason === "provenance_incomplete") return "Ran a query, the data used could not be recorded";
  return "Ran a query, did not finish";
}

/** "What I tried", from the attempts the run made and how many ran a query. */
export function whatITried(status: Failed): string {
  const attempts = status.attempts ?? [];
  const ran = queriesRun(status);
  if (attempts.length === 0) {
    return SERVICE.has(status.failure.reason)
      ? "Stopped while understanding the question. No plan was made and no query was run."
      : "Stopped at the capability check while understanding the question. No plan was made and no query was run.";
  }
  if (attempts.length === 1) {
    return ran ? "1 planning attempt. It ran a query on your data." : "1 planning attempt. It did not run a query on your data.";
  }
  const ranText = ran === 0 ? "None of them ran a query on your data." : `${ran} of them ran a query on your data.`;
  return `${attempts.length} planning attempts. ${ranText}`;
}

/**
 * Screen 8 (Honest failure) and the AI-service-unavailable state (TMP-21; US-07, RC-12, RC-13;
 * prototype flow E). It shows why there is no answer, what was tried and how to rephrase. It
 * never shows an answer, a table or a score (H5, P-1): the failure has no number to show.
 */
export default function FailureScreen({ question, status, onRephrase, onTryAgain, onAsk, onSeeData }: Props) {
  const { failure } = status;
  const service = SERVICE.has(failure.reason);
  const attempts = status.attempts ?? [];
  const suggestions = !service && failure.rephrasing ? [failure.rephrasing] : [];

  return (
    <div className="failure-screen">
      <section role="alert" aria-labelledby="failure-title" className="card failure">
        <span className="eyebrow failure-eyebrow">No answer</span>
        <p className="working-question">“{question}”</p>
        <h2 id="failure-title" className="failure-title">
          {TITLES[failure.reason] ?? DEFAULT_TITLE}
        </h2>
        <p>{failure.message}</p>
        <p className="muted small">
          No numbers are shown: there is no answer and no verification score, because nothing could be verified.
        </p>
        {service && (
          <button type="button" className="primary-button failure-retry" onClick={onTryAgain}>
            Try again
          </button>
        )}
        <div className="failure-actions">
          <button type="button" className="secondary-button" onClick={onRephrase}>
            Rephrase
          </button>
          <button type="button" className="secondary-button" onClick={onSeeData}>
            See what’s in the data
          </button>
        </div>
      </section>

      {suggestions.length > 0 && (
        <div role="group" aria-label="Questions I can answer" className="failure-suggestions">
          {suggestions.map((q) => (
            <button key={q} type="button" className="secondary-button" onClick={() => onAsk(q)}>
              {q} →
            </button>
          ))}
        </div>
      )}

      {/* Verification support is Not available: no answer was released (RC-17, Issue #6). */}
      <NotAvailableCard questionId={status.question_id} />

      <section aria-labelledby="tried-title" className="card failure-details">
        <h2 id="tried-title" className="failure-subtitle">
          What I tried
        </h2>
        <p className="small">
          <b>Capability check:</b> {capabilityLine(status)}
        </p>
        <p className="small" data-testid="what-i-tried">
          {whatITried(status)}
        </p>
        {attempts.length > 0 && (
          <ol className="failure-attempts" aria-label="Attempts">
            {attempts.map((record) => (
              <li key={record.attempt} className={record.ran_query ? "attempt-ran" : "attempt-not-run"}>
                <span className="attempt-head">
                  Attempt {record.attempt} · {attemptOutcome(record)}
                </span>
                <span>{ATTEMPT_REASON[record.reason] ?? "This attempt did not give an answer."}</span>
              </li>
            ))}
          </ol>
        )}
      </section>
    </div>
  );
}
