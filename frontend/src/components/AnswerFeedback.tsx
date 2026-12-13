import { useState } from "react";
import { ApiError, rateAnswer, type Rating } from "../api";

interface Props {
  questionId: string;
  /** The latest recorded rating, when the answer is reopened from History. */
  initial?: Rating | null;
}

const NOTES: Record<Rating, string> = { correct: "Marked correct", incorrect: "Issue flagged" };

/**
 * The feedback buttons on the answer (screen 10; TMP-31, Issue #40; US-09, POLICY P-7). "Correct"
 * is stored as correct and "Flag an issue" as incorrect, each as a new audit event; the latest one
 * counts. Rating changes nothing else: not the answer, its evidence or its verification support.
 * The chosen button is marked by aria-pressed, a heavier outline and weight, and the status line
 * in words, never by colour alone. While saving, a click is ignored (aria-disabled) rather than
 * disabling the button, so keyboard focus stays where it was.
 */
export default function AnswerFeedback({ questionId, initial = null }: Props) {
  const [rating, setRating] = useState<Rating | null>(initial);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | undefined>();

  async function rate(value: Rating) {
    if (saving) return;
    setSaving(true);
    setError(undefined);
    try {
      setRating(await rateAnswer(questionId, value));
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "The rating could not be saved.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div role="group" aria-label="Rate this answer" className="answer-feedback">
      <button
        type="button"
        className="secondary-button"
        aria-pressed={rating === "correct"}
        aria-disabled={saving || undefined}
        onClick={() => rate("correct")}
      >
        <span aria-hidden="true">✓ </span>Correct
      </button>
      <button
        type="button"
        className="secondary-button"
        aria-pressed={rating === "incorrect"}
        aria-disabled={saving || undefined}
        onClick={() => rate("incorrect")}
      >
        Flag an issue
      </button>
      {/* Always mounted, so screen readers announce the note when it appears. */}
      <span role="status" className="small">
        {rating ? `${NOTES[rating]} · saved with ${questionId}` : ""}
      </span>
      {error && (
        <span role="alert" className="small">
          {error}
        </span>
      )}
    </div>
  );
}
