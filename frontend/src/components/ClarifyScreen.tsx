import { useState } from "react";
import type { Alternative } from "../api";

interface Props {
  question: string;
  alternatives: Alternative[];
  /** Go on with the chosen meaning. */
  onContinue: (alternativeId: number) => void;
  /** "None of these, rephrase": runs nothing and returns to Ask. */
  onRephrase: () => void;
  /** True while the choice is being sent. */
  busy?: boolean;
  /** A problem sending the choice. */
  error?: string;
}

/**
 * Screen 4 (Clarify, prototype flow B): the question has more than one meaning, so the user
 * picks one before anything runs (H7, POLICY P-2, US-04). Nothing is preselected, Continue
 * stays disabled until a choice, and every control is a native, labelled form control so it
 * works by keyboard and with screen readers (RC-14, POLICY E-2). Each meaning's words come
 * from the backend's templates (H9), never from the model.
 */
export default function ClarifyScreen({ question, alternatives, onContinue, onRephrase, busy, error }: Props) {
  const [choice, setChoice] = useState<number | null>(null);

  return (
    <section aria-labelledby="clarify-title" className="card clarify">
      <h2 id="clarify-title" className="eyebrow">
        Choose a meaning
      </h2>
      <p className="working-question">“{question}”</p>
      <p className="clarify-intro">
        <strong>Your question can be read more than one way.</strong> Pick the one you mean. No query has been run
        yet, and your choice is saved in the audit record.
      </p>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (choice !== null) onContinue(choice);
        }}
      >
        <fieldset className="clarify-options">
          <legend>Which meaning do you want?</legend>
          {alternatives.map((alt) => {
            const id = `meaning-${alt.id}`;
            return (
              <label key={alt.id} htmlFor={id} className={`clarify-option${choice === alt.id ? " selected" : ""}`}>
                <input
                  id={id}
                  type="radio"
                  name="meaning"
                  value={alt.id}
                  checked={choice === alt.id}
                  onChange={() => setChoice(alt.id)}
                  aria-describedby={`${id}-desc`}
                />
                <span className="clarify-text">
                  <span className="clarify-measure">{alt.measure}</span>
                  <span id={`${id}-desc`} className="muted small">
                    {alt.grouping ? `Grouped by ${alt.grouping}.` : "Not grouped."}{" "}
                    {alt.time_period ? `Time period: ${alt.time_period}.` : "No time period."}
                  </span>
                </span>
              </label>
            );
          })}
        </fieldset>
        {error && (
          <p role="alert" className="file-error">
            {error}
          </p>
        )}
        <div className="clarify-actions">
          <button type="submit" className="primary-button" disabled={choice === null || busy}>
            Continue with this meaning
          </button>
          <button type="button" className="secondary-button" onClick={onRephrase} disabled={busy}>
            None of these, rephrase
          </button>
        </div>
      </form>
    </section>
  );
}
