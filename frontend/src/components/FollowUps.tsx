import type { FollowUp } from "../api";

interface Props {
  followUps: FollowUp[];
  /** Ask the follow-up as a new question: it goes through every stage again (RC-21). */
  onAsk: (question: string) => void;
}

/**
 * Screen 6's follow-up chips (TMP-32, Issue #41): at most three questions built locally from the
 * final checked plan and the dataset's columns, each validated before it is shown (RC-21, US-10).
 * Nothing runs until the user picks one, and then it runs as a new question. None shown when none
 * is valid.
 */
export default function FollowUps({ followUps, onAsk }: Props) {
  if (followUps.length === 0) return null;
  return (
    <section aria-labelledby="follow-ups-title" className="follow-ups">
      <h2 id="follow-ups-title" className="follow-ups-title">
        You could also ask
      </h2>
      <div role="group" aria-label="Suggested follow-ups" className="follow-up-chips">
        {followUps.slice(0, 3).map((f) => (
          <button
            key={f.question}
            type="button"
            className="follow-up"
            title={`${f.question} (uses ${f.basis})`}
            onClick={() => onAsk(f.question)}
          >
            <span>{f.question}</span>
            <span aria-hidden="true"> →</span>
            <span className="follow-up-basis mono">uses {f.basis}</span>
          </button>
        ))}
      </div>
    </section>
  );
}
