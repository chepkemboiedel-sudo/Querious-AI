import { useState, type FormEvent, type KeyboardEvent } from "react";
import type { Dataset, SemanticLayer } from "../api";
import { buildSuggestions } from "../suggestions";

interface Props {
  dataset: Dataset;
  layer: SemanticLayer | null;
  onAsk: (question: string) => void;
  error?: string;
  /** Prefilled text, e.g. the question being rephrased from the Answer screen. */
  initialQuestion?: string;
}

/**
 * Screen 3 (Ask): the "Ask your data" card, suggested questions built from templates over the
 * loaded schema and terms (no model call), and the can / can't scope hint (US-03, RC-14).
 */
export default function AskScreen({ dataset, layer, onAsk, error, initialQuestion = "" }: Props) {
  const [input, setInput] = useState(initialQuestion);
  const [emptyError, setEmptyError] = useState(false);
  const suggestions = buildSuggestions(dataset, layer);

  function submit(event?: FormEvent) {
    event?.preventDefault();
    const question = input.trim();
    if (!question) {
      setEmptyError(true);
      return;
    }
    setEmptyError(false);
    onAsk(question);
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Enter" && !event.shiftKey) submit(event);
  }

  const message = emptyError ? "Type a question first." : error;

  return (
    <div className="ask">
      <form className="card ask-card" aria-label="Ask your data" onSubmit={submit}>
        <label htmlFor="ask" className="ask-label">
          Ask your data
        </label>
        <textarea
          id="ask"
          rows={2}
          value={input}
          onChange={(event) => setInput(event.target.value)}
          onKeyDown={onKeyDown}
          placeholder="e.g. What is total revenue by region?"
          aria-describedby={message ? "ask-error" : undefined}
          aria-invalid={emptyError || undefined}
        />
        <div className="ask-footer">
          <span className="muted small">
            Press Enter to ask, Shift+Enter for a new line.
            <br />
            Operations and risk are previewed before anything runs.
          </span>
          <button type="submit" className="primary-button">
            Ask question
            <span aria-hidden="true"> →</span>
          </button>
        </div>
        {message && (
          <p id="ask-error" role="alert" className="file-error">
            {message}
          </p>
        )}
      </form>

      <section aria-labelledby="suggested-title" className="suggested">
        <div>
          <h2 id="suggested-title" className="suggested-title">
            Suggested for {dataset.name}
          </h2>
          <p className="muted small">
            Built from your columns and business terms. Each suggestion was checked against the schema before it was
            shown.
          </p>
        </div>
        {suggestions.length > 0 ? (
          <ul className="suggestion-grid">
            {suggestions.map((s) => (
              <li key={s.question}>
                <button type="button" className="suggestion" onClick={() => onAsk(s.question)}>
                  <span className="suggestion-q">{s.question}</span>
                  <span className="suggestion-basis mono">uses {s.basis}</span>
                </button>
              </li>
            ))}
          </ul>
        ) : (
          <p>No suggestions yet: this file needs at least one number column or one text column with repeated values.</p>
        )}
      </section>

      <section aria-label="What Querious can and can’t do" className="card scope-hint">
        <div>
          <h3 className="scope-can">Querious can</h3>
          <p>Filter, count, total, average, group, sort and rank the data in this dataset, using your business terms.</p>
        </div>
        <div>
          <h3 className="scope-cant">Querious can’t</h3>
          <p>
            Change or delete data, predict the future, or use data that isn’t in this dataset. It will tell you instead
            of guessing.
          </p>
        </div>
      </section>
    </div>
  );
}
