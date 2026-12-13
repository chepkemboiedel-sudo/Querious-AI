import { useEffect, useState } from "react";
import ReplayPanel from "./ReplayPanel";
import { getEvidence, type Answer, type DataUsed, type Evidence, type HowIGotThis, type Verification } from "../api";

type Loaded = { state: "loading" } | { state: "ready"; evidence: Evidence | null } | { state: "error" };

/** Load the recorded evidence for a finished question (Issue #6). */
export function useEvidence(questionId: string): Loaded {
  const [loaded, setLoaded] = useState<Loaded>({ state: "loading" });
  useEffect(() => {
    let live = true;
    setLoaded({ state: "loading" });
    getEvidence(questionId).then(
      (evidence) => live && setLoaded({ state: "ready", evidence }),
      () => live && setLoaded({ state: "error" }),
    );
    return () => {
      live = false;
    };
  }, [questionId]);
  return loaded;
}

const count = (n: number) => n.toLocaleString("en-US");
const rows = (n: number) => `${count(n)} ${n === 1 ? "row" : "rows"}`;

/**
 * The Verification support card (screen 7; RC-17, US-05). The level and its reasons are the
 * recorded trust assessment, shown as written: no client-side trust logic and never a percentage
 * (H11, AR-8). The level is written out, not shown by colour alone.
 */
export function VerificationCard({ verification, questionId }: { verification: Verification; questionId?: string }) {
  return (
    <section aria-labelledby="verification-title" className="card evidence-card">
      <h2 id="verification-title" className="evidence-title">
        Verification support
      </h2>
      <p className={`support-level support-${verification.level}`} data-testid="support-level">
        {verification.label}
      </p>
      {verification.reasons.length > 0 && (
        <ul className="support-reasons">
          {verification.reasons.map((reason) => (
            <li key={reason}>{reason}</li>
          ))}
        </ul>
      )}
      {verification.note && <p className="muted small">{verification.note}</p>}
      {/* The correction replay (TMP-29, Issue #38), read from the audit log. */}
      <div className="replay-slot" data-testid="replay-slot">
        {questionId && <ReplayPanel questionId={questionId} />}
      </div>
    </section>
  );
}

function DataList({ data }: { data: DataUsed }) {
  return (
    <dl className="data-used">
      <div>
        <dt>Sources</dt>
        <dd>
          {data.sources.join(" + ")}
          {data.dataset ? ` (${data.dataset})` : ""}
        </dd>
      </div>
      <div>
        <dt>Columns</dt>
        <dd>{data.columns.join(", ")}</dd>
      </div>
      {data.rows_considered !== null && (
        <div>
          <dt>Rows considered</dt>
          <dd>{rows(data.rows_considered)} before grouping</dd>
        </div>
      )}
      <div>
        <dt>Filters</dt>
        <dd>{data.filters.length > 0 ? data.filters.join("; ") : "No filters"}</dd>
      </div>
    </dl>
  );
}

function HowDetails({ how, data, answer, evidence }: { how: HowIGotThis; data: DataUsed | null; answer: Answer; evidence: Evidence }) {
  const terms = answer.terms ?? [];
  return (
    <div id="how-i-got-this" className="how-details">
      <div>
        <h3>How I read your question</h3>
        <ul>
          {answer.how_i_read.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      </div>
      {terms.length > 0 && (
        <div>
          <h3>Business terms</h3>
          <dl>
            {terms.map((t) => (
              <div key={t.name}>
                <dt>{t.name}</dt>
                <dd>{t.description}</dd>
              </div>
            ))}
          </dl>
        </div>
      )}
      {how.risk_label && (
        <div>
          <h3>{how.risk_label} risk</h3>
          <ul>
            {how.risk_reasons.map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        </div>
      )}
      {how.check_groups.map((group) => (
        <div key={group.group} data-testid={`checks-${group.group}`}>
          <h3>{group.title}</h3>
          <ul className="check-list">
            {group.checks.map((check) => (
              <li key={check.check}>
                <b className={`check-${check.outcome}`}>{check.outcome_label}</b> {check.name}
                {check.detail ? <span className="muted"> · {check.detail}</span> : null}
              </li>
            ))}
          </ul>
        </div>
      ))}
      <div>
        <h3>Plan in plain English</h3>
        <ol>
          {answer.plan_steps.map((step) => (
            <li key={step}>{step}</li>
          ))}
        </ol>
      </div>
      {how.sql && (
        <div>
          <h3>SQL executed (read-only)</h3>
          <pre className="sql" data-testid="executed-sql">
            {how.sql}
          </pre>
          <p className="muted small">Compiled from the validated plan, not written by the AI.</p>
        </div>
      )}
      <dl className="data-used">
        {data?.per_source && (
          <div>
            <dt>Per source</dt>
            <dd>{data.per_source.map((p) => `${p.table}: ${rows(p.rows)}`).join(" · ")}</dd>
          </div>
        )}
        {data && (
          <div>
            <dt>Returned</dt>
            <dd>
              {rows(data.returned_rows)}
              {data.truncated ? ", the table shows only part of the result (row limit reached)" : ""}
            </dd>
          </div>
        )}
        {data?.fingerprint && (
          <div>
            <dt>Dataset fingerprint</dt>
            <dd>{data.fingerprint}</dd>
          </div>
        )}
        <div>
          <dt>Audit record</dt>
          <dd data-testid="audit-record">
            Question {evidence.record.question_id}, attempt {evidence.record.attempt}
            {evidence.record.sequence !== null ? `, event ${evidence.record.sequence}` : ""}, recorded{" "}
            {evidence.record.recorded_at}
          </dd>
        </div>
        <div>
          <dt>Policies</dt>
          <dd>
            {[how.policies.risk_policy, how.policies.check_registry, how.policies.trust_policy].filter(Boolean).join(" · ")}
          </dd>
        </div>
      </dl>
    </div>
  );
}

/** The Data used card with "How I got this" (screen 7; RC-19, RC-13, US-05). */
export function DataUsedCard({ evidence, answer }: { evidence: Evidence; answer: Answer }) {
  const [open, setOpen] = useState(false);
  const data = evidence.data_used;
  return (
    <section aria-labelledby="data-used-title" className="card evidence-card">
      <h2 id="data-used-title" className="evidence-title">
        Data used
      </h2>
      {data && <DataList data={data} />}
      <button
        type="button"
        className="disclosure"
        aria-expanded={open}
        aria-controls="how-i-got-this"
        onClick={() => setOpen((v) => !v)}
      >
        <span aria-hidden="true">{open ? "▾ " : "▸ "}</span>
        How I got this
      </button>
      {open && <HowDetails how={evidence.how} data={data} answer={answer} evidence={evidence} />}
    </section>
  );
}

/** Screen 7, directly below the answer: the two evidence cards, from the audit record only. */
export default function EvidenceCards({ questionId, answer }: { questionId: string; answer: Answer }) {
  const loaded = useEvidence(questionId);
  if (loaded.state === "loading") {
    return (
      <p className="muted small" role="status">
        Loading the recorded evidence…
      </p>
    );
  }
  if (loaded.state === "error" || loaded.evidence === null) {
    return (
      <p className="muted small" role="status">
        The recorded evidence for this answer could not be loaded.
      </p>
    );
  }
  return (
    <div className="evidence-cards">
      <VerificationCard verification={loaded.evidence.verification} questionId={questionId} />
      <DataUsedCard evidence={loaded.evidence} answer={answer} />
    </div>
  );
}

/**
 * The Verification support card on the failure screen (prototype screen 7, failure state): Not
 * available, never a score (RC-17). When the run recorded a Not available trust assessment, its
 * reasons and note are shown as recorded. When none was recorded (the run stopped before a query
 * ran), a fixed line says so instead: no level is presented as recorded.
 */
export function NotAvailableCard({ questionId }: { questionId: string }) {
  const loaded = useEvidence(questionId);
  if (loaded.state === "loading") return null;
  const verification =
    loaded.state === "ready" && loaded.evidence?.verification.level === "not_available" ? loaded.evidence.verification : null;
  return (
    <section aria-labelledby="verification-title" className="card evidence-card">
      <h2 id="verification-title" className="evidence-title">
        Verification support
      </h2>
      <p className="support-level support-not_available" data-testid="support-level">
        Not available
      </p>
      {verification && verification.reasons.length > 0 && (
        <ul className="support-reasons">
          {verification.reasons.map((reason) => (
            <li key={reason}>{reason}</li>
          ))}
        </ul>
      )}
      {verification ? (
        verification.note && <p className="muted small">{verification.note}</p>
      ) : (
        <p className="muted small" data-testid="not-assessed">
          No answer was released, so no verification support was assessed.
        </p>
      )}
      <div className="replay-slot">
        <ReplayPanel questionId={questionId} label="Attempt replay" details={false} />
      </div>
    </section>
  );
}
