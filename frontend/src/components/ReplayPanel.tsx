import { useState } from "react";
import { getReplay, type Replay } from "../api";

type Loaded = { state: "idle" } | { state: "loading" } | { state: "ready"; replay: Replay } | { state: "error" };

/**
 * "Replay correction" inside the Verification support card ("Attempt replay" on the No answer screen,
 * as in the prototype) (screen 7; TMP-29, Issue #38; US-06,
 * RC-22). It steps through the attempts exactly as the audit log recorded them: stage, outcome
 * ("Not executed", "Executed but failed checks", "Answer released"), reason, error, plan change, and
 * the SQL only when that attempt's query reached the database. It calls no AI and reruns nothing,
 * and it never shows a failed attempt's result.
 */
interface Props {
  questionId: string;
  label?: string;
  /**
   * Show each attempt's plan change and executed SQL. Only "Replay correction" does (POLICY P-3);
   * the No answer screen's "Attempt replay" shows stage, outcome, reason and error, as in the prototype.
   */
  details?: boolean;
}

export default function ReplayPanel({ questionId, label = "Replay correction", details = true }: Props) {
  const [open, setOpen] = useState(false);
  const [loaded, setLoaded] = useState<Loaded>({ state: "idle" });
  const [step, setStep] = useState(0);

  function toggle() {
    const next = !open;
    setOpen(next);
    if (next && loaded.state === "idle") {
      setLoaded({ state: "loading" });
      getReplay(questionId).then(
        (replay) => setLoaded({ state: "ready", replay }),
        () => setLoaded({ state: "error" }),
      );
    }
  }

  const replay = loaded.state === "ready" ? loaded.replay : null;
  const current = replay && replay.attempts.length ? replay.attempts[Math.min(step, replay.attempts.length - 1)] : null;

  return (
    <div className="replay">
      <button type="button" className="disc" onClick={toggle} aria-expanded={open} aria-controls="replay">
        <span aria-hidden="true">{open ? "▾ " : "▸ "}</span>
        {label}
      </button>
      {open && (
        <div id="replay" className="replay-panel">
          {loaded.state === "loading" && <p className="muted small">Loading the recorded attempts…</p>}
          {loaded.state === "error" && (
            <p className="muted small" role="status">
              The recorded attempts could not be loaded.
            </p>
          )}
          {replay && replay.attempts.length === 0 && (
            <p className="small">No planning attempt was recorded for this question.</p>
          )}
          {replay && current && (
            <>
              <div role="group" aria-label="Attempts" className="replay-attempts">
                {replay.attempts.map((a, i) => (
                  <button
                    key={a.attempt}
                    type="button"
                    className="secondary-button"
                    aria-pressed={i === step}
                    onClick={() => setStep(i)}
                  >
                    Attempt {a.attempt}
                  </button>
                ))}
              </div>
              <div aria-live="polite" className="replay-step" data-testid="replay-step">
                <span className="small">
                  Step {step + 1} of {replay.total} · {current.stage_label}
                </span>
                <b>{current.outcome}</b>
                <span>{current.reason}</span>
                {current.error && (
                  <span>
                    <b>Error:</b> {current.error}
                  </span>
                )}
                {current.failed_checks.length > 0 && (
                  <span>
                    <b>Failed checks:</b> {current.failed_checks.join(", ")}
                  </span>
                )}
                {details && current.plan_change.length > 0 && (
                  <div>
                    <b>Plan change:</b>
                    <ul className="replay-changes">
                      {current.plan_change.map((change) => (
                        <li key={change} className="mono small">
                          {change}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
                {!details ? null : current.sql ? (
                  <div>
                    <b>SQL:</b>
                    <pre className="mono small replay-sql">{current.sql}</pre>
                  </div>
                ) : (
                  <span className="muted small">No SQL: this attempt's query did not reach the data.</span>
                )}
              </div>
              <div className="replay-nav">
                <button type="button" className="secondary-button" onClick={() => setStep(step - 1)} disabled={step === 0}>
                  Previous
                </button>
                <button
                  type="button"
                  className="secondary-button"
                  onClick={() => setStep(step + 1)}
                  disabled={step >= replay.attempts.length - 1}
                >
                  Next
                </button>
              </div>
              {replay.outcome && <p className="small">Final outcome: {replay.outcome.text}</p>}
            </>
          )}
          {replay && <p className="muted small">{replay.note}</p>}
        </div>
      )}
    </div>
  );
}
