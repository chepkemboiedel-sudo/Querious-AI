import type { QuestionStatus, Stage } from "../api";
import PlanPreviewBlock, { previewSummary } from "./PlanPreview";

interface Props {
  question: string;
  /** The latest polled status; null until the first reply. */
  status: QuestionStatus | null;
  /** A problem reaching the server while polling. */
  error?: string;
  onAskAnother: () => void;
}

const STAGES: { id: Stage; label: string }[] = [
  { id: "understanding", label: "Understanding your question" },
  { id: "planning", label: "Planning the query" },
  { id: "checking", label: "Checking the plan" },
  { id: "running", label: "Running on your data (read-only)" },
];

type StepState = "done" | "active" | "failed" | "waiting";

// Each state has its own glyph and words, so status is never shown by colour alone (E-2).
const GLYPH: Record<StepState, string> = { done: "✓", active: "…", failed: "!", waiting: "" };
const WORDS: Record<StepState, string> = {
  done: "Done",
  active: "In progress",
  failed: "Problem found",
  waiting: "Waiting",
};

function stepStates(status: QuestionStatus | null): StepState[] {
  const current = status?.stage ? STAGES.findIndex((s) => s.id === status.stage) : 0;
  return STAGES.map((_, i) => {
    if (status?.state === "done") return "done";
    if (i < current) return "done";
    if (i > current) return "waiting";
    return status?.state === "failed" ? "failed" : "active";
  });
}

/**
 * Screen 5 (Working): the four named stages, from polling the question about every 500 ms
 * (OD-6, AR-12). Once the plan is checked, the "Ask your data" card and the preview show its
 * operations and risk class before the query runs (#36, RC-20). It shows no SQL and no plan (RC-13).
 */
export default function WorkingScreen({ question, status, error, onAskAnother }: Props) {
  const states = stepStates(status);
  const running = status?.stage === "running";
  const finished = status?.state === "done" || status?.state === "failed";
  // The checked plan's preview (#36): only while working, and only once the plan is checked.
  const preview = status?.state === "working" ? (status.preview ?? null) : null;

  return (
    <section aria-labelledby="working-title" className="card working">
      <div className="working-head">
        <h2 id="working-title" className="eyebrow">
          Working
        </h2>
      </div>
      <section aria-label="Ask your data" className="ask-card ask-card-readonly">
        <span className="ask-label">Ask your data</span>
        <p className="working-question">“{question}”</p>
        <p className="muted small ask-preview">
          {preview ? previewSummary(preview) : "Operations and risk are previewed before anything runs."}
        </p>
      </section>
      {preview && <PlanPreviewBlock preview={preview} />}
      <ol className="stages" aria-live="polite">
        {STAGES.map((stage, i) => (
          <li key={stage.id} className={`stage stage-${states[i]}`}>
            <span aria-hidden="true" className="stage-dot">
              {GLYPH[states[i]]}
            </span>
            <span className="stage-label">{stage.label}</span>
            <span className="stage-status">{WORDS[states[i]]}</span>
          </li>
        ))}
      </ol>
      {status?.state === "failed" && (
        <div role="alert" className="file-error">
          <p>{status.failure.message}</p>
        </div>
      )}
      {error && (
        <p role="alert" className="file-error">
          {error}
        </p>
      )}
      <p className="muted small">
        {running || status?.state === "done"
          ? "Running one read-only query on your data, within the 15-second limit."
          : "Nothing has been run on your data yet."}
      </p>
      {(finished || error) && (
        <button type="button" className="secondary-button" onClick={onAskAnother}>
          Ask another question
        </button>
      )}
    </section>
  );
}
